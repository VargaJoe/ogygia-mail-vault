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
if __package__:
    from . import distribution_terms as terms
    from .package_provenance import package_tree, verify_package_zip
else:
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


def git(root, *arguments):
    return subprocess.check_output(
        ["git", *arguments], cwd=root, text=True, encoding="utf-8",
    ).strip()


def image_digest(image, local_candidate):
    """A local candidate can be tested before a registry receipt exists."""
    digest = image.get("local_digest")
    require(isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest),
            "Invalid local image digest")
    if local_candidate:
        require(image.get("push_requested") is False and "remote_digest" not in image,
                "Local candidates require an unpublished build receipt")
    else:
        require(image.get("push_requested") is True and image.get("remote_digest") == digest,
                "Need verified remote/local image digest equality")
    return digest


def write_member(archive, path, name):
    """Keep package hashes stable when the same inputs are staged again."""
    require(not path.is_symlink() and path.is_file(), "Expected a regular release file")
    entry = zipfile.ZipInfo(name)
    entry.create_system = 3
    entry.external_attr = (0o100755 if name == "redeploy.sh" else 0o100644) << 16
    entry.compress_type = zipfile.ZIP_DEFLATED
    entry.file_size = path.stat().st_size
    with path.open("rb") as src, archive.open(entry, "w") as dst:
        shutil.copyfileobj(src, dst)


def zip_directory(directory, destination):
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                write_member(archive, path, path.relative_to(directory).as_posix())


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


def image_reference(image, by_tag):
    reference = {"image": image["image_ref"]}
    if not by_tag:
        reference["digest"] = image["local_digest"]
    return reference


def assemble_documents(stage, upload, names, windows_directory, version, head, reference, source_root):
    """Build and check both document bundles independently of registry operations."""
    deployment = stage / "deployment"
    deployment.mkdir()
    for name in ("docker-compose.yml", ".env.example", "README.md", "redeploy.sh"):
        text = (source_root / "deployment" / name).read_text(encoding="utf-8")
        text = text.replace("${OGYGIA_IMAGE_TAG:-latest}", "${OGYGIA_IMAGE_TAG:-" + version + "}")
        text = text.replace("OGYGIA_IMAGE_TAG=latest", "OGYGIA_IMAGE_TAG=" + version)
        (deployment / name).write_text(text, encoding="utf-8", newline="\n")
    terms.stage(deployment)
    shutil.copyfile(source_root / "docs/alpha-testing.md", deployment / "ALPHA-TESTING.md")
    (deployment / "image.json").write_text(json.dumps({"version": version, "sourceCommit": head,
        **reference,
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
    parser.add_argument("--source-checkout", type=Path, default=ROOT,
                        help="Clean application checkout matching the build receipts")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local-candidate", action="store_true",
                      help="Stage local tests under candidate/ without a registry receipt")
    mode.add_argument("--image-by-tag", action="store_true",
                      help="Prepare a version-tagged Compose bundle before the manual Docker build")
    parser.add_argument("--windows-package", required=True, type=Path)
    parser.add_argument("--windows-directory", required=True, type=Path)
    parser.add_argument("--ci-receipt", required=True, type=Path)
    parser.add_argument("--archive-receipt", required=True, type=Path)
    parser.add_argument("--smtp-receipt", required=True, type=Path)
    parser.add_argument("--image-receipt", required=True, type=Path)
    parser.add_argument("--image-sources", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    source_root = args.source_checkout.resolve(strict=True)
    require(Path(git(source_root, "rev-parse", "--show-toplevel")).resolve() == source_root,
            "Expected the root of the application checkout")
    head = git(source_root, "rev-parse", "HEAD")
    require(not git(source_root, "status", "--porcelain", "--untracked-files=all"),
            "Release source must be committed and clean")
    terms.check_project(source_root)
    for name in (*terms.FILES, *terms.NOTICES.values(), "packaging/licenses/upstream-sources.json"):
        require((source_root / name).read_bytes() == (ROOT / name).read_bytes(),
                f"Release materials differ from the application checkout: {name}")
    project = tomllib.loads((source_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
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
    image_digest(image, args.local_candidate or args.image_by_tag)
    reference = image_reference(image, args.image_by_tag)
    require(image.get("ci_receipt_sha256") == sha256(args.ci_receipt),
            "Image and release must use the same CI receipt")
    require(image.get("image_ref") == f"vargajoe/ogygia-mail-vault:{version}", "Docker version is not release-pinned")
    require(len(image.get("smoke", [])) == 2 and
            {item["platform"] for item in image["smoke"]
             if item.get("sqlcipher") == item.get("http_health_and_ui") == "passed"}
            == {"linux/amd64", "linux/arm64"},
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
    upload = output / ("candidate" if args.local_candidate else "upload")
    upload.mkdir()
    if args.local_candidate:
        (output / "LOCAL-ONLY.txt").write_text(
            "Local test packages. Verify the remote image digest and restage before distribution.\n",
            encoding="utf-8")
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
            assemble_documents(stage, upload, names, args.windows_directory, version, head, reference, source_root)

        # Keep both source records available to the owner, outside the
        # public upload allowlist. Publishing application sources is a separate
        # owner decision, never an automatic consequence of staging binaries.
        private = output / "private"
        private.mkdir()
        source = private / f"Ogygia-{version}-source.zip"
        git(source_root, "archive", "--format=zip", f"--output={source}", head)
        # Keep third-party source delivery independent of the private app archive.
        component_zip = private / f"Ogygia-{version}-component-sources.zip"
        with zipfile.ZipFile(component_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for relative in sorted([item["path"] for item in source_files] + ["sources-result.json"]):
                path = args.image_sources / relative
                require(not path.is_symlink(), "Source artifacts cannot be symlinks")
                write_member(archive, path, "third-party-sources/" + relative)
            for name in ("Dockerfile", "requirements.txt", "THIRD_PARTY_NOTICES.md", "LICENSE",
                         terms.ARTWORK, "scripts/collect_image_sources.py"):
                write_member(archive, source_root / name, name)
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
        template = json.loads((source_root / "website/release-manifest.json").read_text(encoding="utf-8"))
        require(template["version"] == version, "Website template version differs from release")
        titles = {item["id"]: item["title"] for item in template["assets"]}
        require(set(titles) == set(names), "Website template differs from the public upload allowlist")
        manifest = {"version": version, "sourceCommit": head, "platforms": template["platforms"],
            "assets": [{"id": key, "title": titles[key], "platform": key if key in {"windows", "deployment"} else "resources",
                        "filename": name, "bytes": (upload / name).stat().st_size, "sha256": sha256(upload / name)} for key, name in names.items()],
            "docker": reference}
        (output / "release-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (output / "archive-lists.json").write_text(json.dumps(archive_lists, indent=2) + "\n", encoding="utf-8")
        require({p.name for p in upload.iterdir()} == set(names.values()), "Upload allowlist changed")
        directory_key = "candidate_directory" if args.local_candidate else "upload_directory"
        print(json.dumps({"status": "local-candidate" if args.local_candidate else "prepared",
                          "source_commit": head, "version": version,
                          directory_key: str(upload), "files": manifest["assets"]}, indent=2))
    except Exception:
        (output / "INCOMPLETE.txt").write_text("Preparation failed. Do not upload this directory.\n", encoding="utf-8")
        raise


if __name__ == "__main__":
    main()
