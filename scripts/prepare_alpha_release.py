"""Stage an allowlisted alpha upload folder from verified, committed packages.

Builds and smoke tests run separately. This command never uploads, tags, merges
or reads local mail. Its output and generated website manifest stay under .build.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from pathlib import Path
import distribution_terms as terms
from package_provenance import package_tree, verify_package_zip

ROOT = Path(__file__).resolve().parents[1]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git(*arguments):
    return subprocess.check_output(
        ["git", "-c", f"safe.directory={ROOT.as_posix()}", *arguments],
        cwd=ROOT, text=True, encoding="utf-8",
    ).strip()


def zip_directory(directory, destination):
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                require(not path.is_symlink(), "Release input cannot contain symlinks")
                archive.write(path, path.relative_to(directory).as_posix())


def audit_archive(path, *, source=False):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        require(len(set(names)) == len(names), f"Duplicate ZIP entries: {path.name}")
        require(archive.testzip() is None, f"ZIP CRC failure: {path.name}")
        for name in names:
            parts = Path(name).parts
            require(not name.startswith(("/", "\\")) and ".." not in parts,
                    f"Unsafe ZIP entry: {path.name}")
            lower = name.lower()
            require(not any(part in {".git", ".build", "artifacts", "vaults", "logs"} for part in parts),
                    f"Private/runtime directory in {path.name}: {name}")
            require(not re.search(r"(?:\.cbox(?:\..*)?|\.env|owner-private\.json|smtp-client-private\.json|local_access\.txt)$", lower),
                    f"Private/runtime file in {path.name}: {name}")
        if not source:
            require(not any(name.lower().endswith((".pfx", ".p12", ".key")) for name in names),
                    f"Unexpected key material in {path.name}")
    return names


def assemble_documents(stage, upload, names, windows_directory, version, head, image):
    """Build and check both document bundles independently of registry operations."""
    deployment = stage / "deployment"
    deployment.mkdir()
    for name in ("docker-compose.yml", ".env.example", "README.md", "redeploy.sh"):
        text = (ROOT / "deployment" / name).read_text(encoding="utf-8")
        text = text.replace("${OGYGIA_IMAGE_TAG:-latest}", "${OGYGIA_IMAGE_TAG:-" + version + "}")
        text = text.replace("OGYGIA_IMAGE_TAG=latest", "OGYGIA_IMAGE_TAG=" + version)
        (deployment / name).write_text(text, encoding="utf-8", newline="\n")
    terms.stage(deployment)
    shutil.copyfile(ROOT / "docs/alpha-testing.md", deployment / "ALPHA-TESTING.md")
    (deployment / "image.json").write_text(json.dumps({"version": version, "sourceCommit": head,
        "image": image["image_ref"], "digest": image["remote_digest"],
        "platforms": ["linux/amd64", "linux/arm64"]}, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["docker", "compose", "-f", str(deployment / "docker-compose.yml"),
                    "--env-file", str(deployment / ".env.example"), "config", "--quiet"], check=True)
    zip_directory(deployment, upload / names["deployment"])
    notices = stage / "notices"
    shutil.copytree(windows_directory / "notices", notices)
    terms.stage(notices)
    zip_directory(notices, upload / names["notices"])
    for kind in ("deployment", "notices"):
        terms.verify_archive(upload / names[kind], kind)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows-package", required=True, type=Path)
    parser.add_argument("--windows-directory", required=True, type=Path)
    parser.add_argument("--ci-receipt", required=True, type=Path)
    parser.add_argument("--archive-receipt", required=True, type=Path)
    parser.add_argument("--smtp-receipt", required=True, type=Path)
    parser.add_argument("--image-receipt", required=True, type=Path)
    parser.add_argument("--image-sources", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    head = git("rev-parse", "HEAD")
    require(not git("status", "--porcelain", "--untracked-files=all"), "Release source must be committed and clean")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = re.sub(r"a(\d+)$", r"-alpha.\1", project["version"])
    require(re.fullmatch(r"\d+\.\d+\.\d+-alpha\.\d+", version), "Expected an alpha version")
    ci = json.loads(args.ci_receipt.read_text(encoding="utf-8-sig"))
    require(ci.get("status") == "passed" and ci.get("head_sha") == head and ci.get("tracked_dirty") is False
            and not ci.get("untracked_files"), "Need a clean passed full CI receipt for this exact commit")
    built = json.loads((args.windows_directory / "build-info.json").read_text(encoding="utf-8"))
    require(built["source_commit"] == head and built["version"] == project["version"], "Windows provenance mismatch")
    exe_hash = sha256(args.windows_directory / "Ogygia.exe")
    package = package_tree(args.windows_directory)
    for label, receipt in (("archive", args.archive_receipt), ("SMTP", args.smtp_receipt)):
        value = json.loads(receipt.read_text(encoding="utf-8-sig"))
        require(value.get("passed") is True and value.get("executable_sha256") == exe_hash,
                f"Need a passed {label} receipt for this exact executable")
        require(value.get("package_tree") == package, f"{label} receipt does not cover all tested portable files")
    verify_package_zip(args.windows_package, package)
    image = json.loads(args.image_receipt.read_text(encoding="utf-8-sig"))
    require(image.get("status") == "passed" and image.get("head_sha") == head,
            "Docker receipt must pass on the exact release commit")
    require(image.get("remote_digest") == image.get("local_digest")
            and re.fullmatch(r"sha256:[0-9a-f]{64}", image.get("remote_digest", "")),
            "Need verified remote/local image digest equality")
    require(image.get("image_ref") == f"vargajoe/ogygia-mail-vault:{version}", "Docker version is not release-pinned")
    require({item["platform"] for item in image.get("smoke", [])} == {"linux/amd64", "linux/arm64"},
            "Both Docker architectures need runtime smoke")
    sources = json.loads((args.image_sources / "sources-result.json").read_text(encoding="utf-8"))
    require(image.get("sources_receipt_sha256") == sha256(args.image_sources / "sources-result.json"),
            "Corresponding-source receipt changed after image verification")
    require(sources.get("status") == "passed", "Docker corresponding-source collection must pass")
    require(sources.get("image_digest") == image["local_digest"], "Corresponding sources belong to another image")
    require(sources.get("head_sha") == head, "Corresponding sources belong to another source commit")
    source_files = sources.get("files", [])
    require(source_files and len({item["path"] for item in source_files}) == len(source_files), "Missing or duplicate source inventory")
    actual_source_files = {path.relative_to(args.image_sources).as_posix() for path in args.image_sources.rglob("*")
                           if path.is_file() and path.suffix != ".log" and path.name != "sources-result.json"}
    require(actual_source_files == {item["path"] for item in source_files}, "Unlisted corresponding-source files present")
    for item in source_files:
        path = (args.image_sources / item["path"]).resolve()
        require(path.is_relative_to(args.image_sources.resolve()) and path.is_file()
                and path.stat().st_size == item["bytes"] and sha256(path) == item["sha256"],
                "Corresponding-source bytes changed after collection")

    output = args.output.resolve()
    require(output.is_relative_to(ROOT / ".build") and not output.exists(), "Choose a fresh output below .build")
    output.mkdir(parents=True)
    upload = output / "upload"
    upload.mkdir()
    names = {key: f"Ogygia-{version}-{suffix}.zip" for key, suffix in (
        ("windows", "windows-x64"), ("deployment", "deployment"), ("notices", "notices"))}
    try:
        shutil.copyfile(args.windows_package, upload / names["windows"])
        verify_package_zip(upload / names["windows"], package)
        with zipfile.ZipFile(upload / names["windows"]) as archive:
            require(json.loads(archive.read("build-info.json")) == built, "Windows ZIP provenance differs from the tested folder")
            require(hashlib.sha256(archive.read("Ogygia.exe")).hexdigest() == exe_hash, "Windows ZIP executable differs")
        with tempfile.TemporaryDirectory(dir=output, prefix="stage-") as temporary:
            stage = Path(temporary)
            assemble_documents(stage, upload, names, args.windows_directory, version, head, image)

        # Keep both source records available to the owner, outside the
        # public upload allowlist. Publishing application sources is a separate
        # owner decision, never an automatic consequence of staging binaries.
        private = output / "private"
        private.mkdir()
        source = private / f"Ogygia-{version}-source.zip"
        subprocess.run(["git", "-c", f"safe.directory={ROOT.as_posix()}", "archive", "--format=zip",
                        f"--output={source}", head], cwd=ROOT, check=True)
        # Keep third-party source delivery independent of the private app archive.
        component_zip = private / f"Ogygia-{version}-component-sources.zip"
        with zipfile.ZipFile(component_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for relative in sorted([item["path"] for item in source_files] + ["sources-result.json"]):
                path = args.image_sources / relative
                require(not path.is_symlink(), "Source artifacts cannot be symlinks")
                archive.write(path, "third-party-sources/" + relative)
            for name in ("Dockerfile", "requirements.txt", "THIRD_PARTY_NOTICES.md", "LICENSE",
                         terms.ARTWORK, "scripts/collect_image_sources.py"):
                archive.write(ROOT / name, name)
        audit_archive(component_zip, source=True)
        with zipfile.ZipFile(component_zip) as archive:
            for item in source_files:
                with archive.open("third-party-sources/" + item["path"]) as stream:
                    require(hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"],
                            "Component source archive mismatch")
        (private / "archive-list.json").write_text(json.dumps(audit_archive(source, source=True), indent=2) + "\n", encoding="utf-8")
        terms.verify_archive(source, "source")
        terms.verify_archive(upload / names["windows"], "portable")
        archive_lists = {name: audit_archive(upload / name) for name in names.values()}
        sums = "".join(f"{sha256(upload / name)}  {name}\n" for name in sorted(names.values()))
        (upload / "SHA256SUMS").write_text(sums, encoding="ascii", newline="\n")
        names["checksums"] = "SHA256SUMS"
        template = json.loads((ROOT / "website/release-manifest.json").read_text(encoding="utf-8"))
        require(template["version"] == version, "Website template version differs from release")
        titles = {item["id"]: item["title"] for item in template["assets"]}
        require(set(titles) == set(names), "Website template differs from the public upload allowlist")
        manifest = {"version": version, "sourceCommit": head, "platforms": template["platforms"],
            "assets": [{"id": key, "title": titles[key], "platform": key if key in {"windows", "deployment"} else "resources",
                        "filename": name, "bytes": (upload / name).stat().st_size, "sha256": sha256(upload / name)} for key, name in names.items()],
            "docker": {"image": image["image_ref"], "digest": image["remote_digest"]}}
        (output / "release-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (output / "archive-lists.json").write_text(json.dumps(archive_lists, indent=2) + "\n", encoding="utf-8")
        require({p.name for p in upload.iterdir()} == set(names.values()), "Upload allowlist changed")
        print(json.dumps({"status": "prepared", "source_commit": head, "version": version,
                          "upload_directory": str(upload), "files": manifest["assets"]}, indent=2))
    except Exception:
        (output / "INCOMPLETE.txt").write_text("Preparation failed. Do not upload this directory.\n", encoding="utf-8")
        raise


if __name__ == "__main__":
    main()
