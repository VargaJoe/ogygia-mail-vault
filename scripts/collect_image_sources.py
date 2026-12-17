"""Collect exact corresponding sources from both locally built image platforms.

  python scripts/collect_image_sources.py --image LOCAL-CANDIDATE --commit SHA --output .build/NEW-DIRECTORY

Only disposable, UUID-named containers are created. They receive no host mounts,
credentials or host environment, and never run the application. Debian source
archives, installed-package copyright files, installed Python distribution
sdists and the exact CPython tarball are retained with SHA256 inventories.
Unavailable exact versions fail the collection; newer sources are never used.
Docker Desktop's multiarchitecture containerd image store is required.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid


REPO = Path(__file__).resolve().parents[1]
PLATFORMS = ("linux/amd64", "linux/arm64")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

# This program runs only inside an owned container, whose entrypoint is Python.
# All subprocess arguments and URLs come from validated installed inventories.
CONTAINER_PROGRAM = r'''
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import urllib.parse
import urllib.request

root = Path(sys.argv[1])
expected_arch = sys.argv[2]
root.mkdir(exist_ok=False)
for name in ('debian', 'python', 'copyright'):
    (root / name).mkdir()
result = {'status': 'failed', 'stage': 'inventory', 'missing_sources': [], 'debian_sources': [], 'python_sources': []}

def check(condition, message):
    if not condition:
        raise RuntimeError(message)

def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()

def clean_log(value):
    value = re.sub(r'(https?://)[^/\s@]+@', r'\1[redacted]@', value)
    return re.sub(r'(?im)^(Authorization|Proxy-Authorization):.*$', r'\1: [redacted]', value)

def command(arguments, *, cwd=None):
    process = subprocess.run(arguments, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env=dict(os.environ, DEBIAN_FRONTEND='noninteractive'))
    with (root / 'download.log').open('a', encoding='utf-8') as output:
        output.write(clean_log(process.stdout.decode('utf-8', errors='replace')))
    return process.returncode

def safe_name(value):
    check(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+~-]*', value), 'Unsafe archive/package filename')
    return value

def public_url(value, hosts):
    parsed = urllib.parse.urlsplit(value)
    check(parsed.scheme == 'https' and parsed.hostname in hosts and not parsed.username and not parsed.password
          and parsed.port in (None, 443), 'Source download is not an approved public HTTPS URL')
    return value

class PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        public_url(url, {'pypi.org', 'files.pythonhosted.org', 'www.python.org'})
        return super().redirect_request(request, response, code, message, headers, url)

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), PublicRedirects())

def download(url, filename, expected_hash):
    safe_name(filename)
    check(re.fullmatch(r'[0-9a-f]{64}', expected_hash or ''), 'Missing exact source SHA256')
    target = root / 'python' / filename
    public_url(url, {'files.pythonhosted.org', 'www.python.org'})
    with opener.open(url, timeout=90) as response, target.open('xb') as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
    check(sha256(target) == expected_hash, 'Downloaded source SHA256 mismatch')
    return {'filename': filename, 'sha256': expected_hash, 'bytes': target.stat().st_size, 'url': url}

def enable_source_indexes():
    sources = sorted(Path('/etc/apt/sources.list.d').glob('*.sources'))
    legacy = [Path('/etc/apt/sources.list'), *sorted(Path('/etc/apt/sources.list.d').glob('*.list'))]
    enabled = False
    for path in sources:
        original = path.read_text()
        for url in re.findall(r'https?://\S+', original):
            parsed = urllib.parse.urlsplit(url)
            check(not parsed.username and not parsed.password, 'APT source embeds authentication')
        lines = []
        for line in original.splitlines():
            match = re.fullmatch(r'(Types\s*:\s*)(.*)', line, re.I)
            if match and 'deb' in match.group(2).split():
                kinds = match.group(2).split()
                if 'deb-src' not in kinds:
                    kinds.append('deb-src')
                line = match.group(1) + ' '.join(kinds)
                enabled = True
            lines.append(line)
        path.write_text('\n'.join(lines) + '\n')
    for path in legacy:
        if not path.exists():
            continue
        original = path.read_text()
        for url in re.findall(r'https?://\S+', original):
            parsed = urllib.parse.urlsplit(url)
            check(not parsed.username and not parsed.password, 'APT source embeds authentication')
        additions = [re.sub(r'^\s*deb\s+', 'deb-src ', line) for line in original.splitlines()
                     if re.match(r'^\s*deb\s+', line)]
        if additions:
            path.write_text(original.rstrip() + '\n' + '\n'.join(additions) + '\n')
            enabled = True
    check(enabled, 'No actual Debian binary repositories available to enable matching source indexes')
    (root / 'apt-sources.json').write_text(json.dumps({str(path): path.read_text() for path in [*sources, *legacy]
                                                    if path.exists()}, indent=2))

def validate_dsc(name, version):
    for path in (root / 'debian').glob('*.dsc'):
        text = path.read_text()
        if re.search(r'^Source: ' + re.escape(name) + r'\s*$', text, re.M) and re.search(r'^Version: ' + re.escape(version) + r'\s*$', text, re.M):
            block = re.search(r'^Checksums-Sha256:\n((?: .+\n)+)', text, re.M)
            check(block is not None, 'Debian source descriptor lacks SHA256 members')
            members = []
            for line in block.group(1).splitlines():
                checksum, size, filename = line.split()
                member = root / 'debian' / safe_name(filename)
                check(member.is_file() and member.stat().st_size == int(size) and sha256(member) == checksum,
                      'Debian source descriptor member missing or hash mismatch')
                members.append(filename)
            check(members, 'Debian source descriptor is empty')
            return {'name': name, 'version': version, 'descriptor': path.name, 'members': members}
    raise RuntimeError('Exact Debian source descriptor missing')

try:
    architecture = subprocess.check_output(['dpkg', '--print-architecture'], text=True).strip()
    check(architecture == expected_arch, 'Actual Debian image architecture mismatch')
    check(platform.machine().lower() in {'amd64': {'x86_64', 'amd64'}, 'arm64': {'aarch64', 'arm64'}}[expected_arch],
          'Actual interpreter platform mismatch')
    query = '${binary:Package}\t${Version}\t${Architecture}\t${source:Package}\t${source:Version}\t${db:Status-Status}\n'
    installed = subprocess.check_output(['dpkg-query', '-W', '-f=' + query], text=True)
    (root / 'installed-dpkg.tsv').write_text(installed)
    packages, sources = [], set()
    for line in installed.splitlines():
        binary, version, arch, source, source_version, state = line.split('\t')
        if state != 'installed':
            continue
        safe_name(source)
        check(re.fullmatch(r'[A-Za-z0-9.+:~_-]+', source_version or ''), 'Missing/invalid exact Debian source version')
        package = {'package': binary, 'version': version, 'architecture': arch,
                   'source_package': source, 'source_version': source_version}
        copyright = Path('/usr/share/doc') / safe_name(binary.split(':')[0]) / 'copyright'
        if copyright.is_file():
            destination = root / 'copyright' / (binary.replace(':', '_') + '.copyright')
            destination.write_bytes(copyright.read_bytes())
            package['copyright_file'] = 'copyright/' + destination.name
        else:
            package['copyright_file'] = None
        packages.append(package)
        sources.add((source, source_version))
    python_packages = sorted({(distribution.metadata['Name'], distribution.version)
                              for distribution in importlib.metadata.distributions()})
    inventory = {'architecture': architecture, 'machine': platform.machine(), 'python_version': platform.python_version(),
                 'dpkg_packages': packages, 'python_distributions': [{'name': name, 'version': version} for name, version in python_packages]}
    (root / 'inventory.json').write_text(json.dumps(inventory, indent=2))
    result['stage'] = 'debian-indexes'
    enable_source_indexes()
    check(command(['apt-get', 'update']) == 0, 'Debian source index update failed')
    result['stage'] = 'debian-sources'
    for name, version in sorted(sources):
        result['current_source'] = {'ecosystem': 'debian', 'name': name, 'version': version}
        if command(['apt-get', 'source', '--download-only', '--only-source', name + '=' + version], cwd=root / 'debian') != 0:
            result['missing_sources'].append({'ecosystem': 'debian', 'name': name, 'version': version})
            continue
        result['debian_sources'].append(validate_dsc(name, version))
    result['stage'] = 'python-sources'
    for name, version in python_packages:
        result['current_source'] = {'ecosystem': 'pypi', 'name': name, 'version': version}
        safe_name(name)
        check(re.fullmatch(r'[A-Za-z0-9.+!_-]+', version), 'Invalid installed Python distribution version')
        url = 'https://pypi.org/pypi/' + urllib.parse.quote(name, safe='') + '/' + urllib.parse.quote(version, safe='') + '/json'
        try:
            with opener.open(url, timeout=60) as response:
                metadata = json.load(response)
            files = sorted((item for item in metadata['urls'] if item['packagetype'] == 'sdist'), key=lambda item: item['filename'])
            check(files, 'Exact installed distribution has no public source archive')
            chosen = files[0]
            fetched = download(chosen['url'], chosen['filename'], chosen['digests']['sha256'])
            result['python_sources'].append({'name': name, 'version': version, **fetched})
        except Exception:
            result['missing_sources'].append({'ecosystem': 'pypi', 'name': name, 'version': version})
    result['stage'] = 'cpython-source'
    version = platform.python_version()
    result['current_source'] = {'ecosystem': 'cpython', 'name': 'Python', 'version': version}
    check(os.environ.get('PYTHON_VERSION') == version, 'Base image Python version differs from actual interpreter')
    python_hash = os.environ.get('PYTHON_SHA256', '')
    filename = 'Python-' + safe_name(version) + '.tar.xz'
    result['cpython_source'] = download('https://www.python.org/ftp/python/' + version + '/' + filename, filename, python_hash)
    check(not result['missing_sources'], 'One or more exact installed source versions could not be collected')
    result.pop('current_source', None)
    result.update(status='passed', stage='complete')
except Exception as error:
    result['error_type'] = type(error).__name__
finally:
    (root / 'source-status.json').write_text(json.dumps(result, indent=2))
    print(json.dumps({'status': result['status'], 'stage': result['stage'], 'missing_sources': len(result['missing_sources'])}))
sys.exit(0 if result['status'] == 'passed' else 1)
'''


class CollectionFailure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise CollectionFailure(message)


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def clean_log(value):
    value = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", value)
    return re.sub(r"(?im)^(Authorization|Proxy-Authorization):.*$", r"\1: [redacted]", value)


def docker(arguments, *, log=None, timeout=120, allow_failure=False):
    process = subprocess.run(["docker", *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if log is not None:
        with log.open("a", encoding="utf-8") as output:
            output.write(clean_log(process.stdout.decode("utf-8", errors="replace")))
            output.write(clean_log(process.stderr.decode("utf-8", errors="replace")))
    require(allow_failure or process.returncode == 0, "Docker operation failed; inspect the private download logs")
    return process


def image_identity(image, expected_commit):
    values = json.loads(docker(["image", "inspect", image]).stdout)
    require(len(values) == 1, "Local image reference did not identify exactly one image")
    value = values[0]
    descriptor = value.get("Descriptor") or {}
    digest = descriptor.get("digest", "") if descriptor.get("mediaType") in {
        "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"} else ""
    if not DIGEST.fullmatch(digest):
        rows = docker(["image", "ls", "--digests", "--no-trunc", "--format", "{{json .}}", image]).stdout.decode().splitlines()
        found = {json.loads(row).get("Digest", "") for row in rows}
        found = {item for item in found if DIGEST.fullmatch(item)}
        require(len(found) == 1, "Docker could not identify an unambiguous local multiarchitecture image digest")
        digest = found.pop()
    labels = (value.get("Config") or {}).get("Labels") or {}
    revision = labels.get("org.opencontainers.image.revision")
    require(isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision), "Image lacks a full OCI source revision label")
    if expected_commit:
        require(revision == expected_commit, "Image OCI source revision differs from --commit")
    # Do not retain the full image configuration: it may include environment data.
    public_labels = {key: labels[key] for key in ("org.opencontainers.image.revision", "org.opencontainers.image.source",
                     "org.opencontainers.image.version", "org.opencontainers.image.licenses") if key in labels}
    require(all("@" not in entry.split("://", 1)[-1].split("/", 1)[0]
                for entry in public_labels.values() if "://" in entry), "Image label contains URL credentials")
    return {"image_digest": digest, "head_sha": revision, "labels": public_labels}


def deduplicate_sources(platform_root, root):
    for ecosystem in ("debian", "python"):
        incoming = platform_root / ecosystem
        destination = root / "sources" / ecosystem
        destination.mkdir(parents=True, exist_ok=True)
        for source in sorted(incoming.iterdir()):
            require(not source.is_symlink(), "Source download directory contains a symbolic link")
            if source.is_dir():
                # APT may leave an empty partial/ directory; it is not a source.
                require(not any(source.iterdir()), "Unexpected nested source download content")
                continue
            target = destination / source.name
            if target.exists():
                require(target.stat().st_size == source.stat().st_size and file_hash(target) == file_hash(source),
                        "Platforms returned conflicting content for the same source archive filename")
                source.unlink()
            else:
                source.replace(target)


def collect_platform(image, platform_name, root, run_id, report):
    architecture = platform_name.split("/")[1]
    platform_root = root / "platforms" / platform_name.replace("/", "-")
    platform_root.mkdir(parents=True)
    log = platform_root / "docker.log"
    inspect = json.loads(docker(["image", "inspect", "--platform", platform_name, image]).stdout)[0]
    require(inspect.get("Os") == "linux" and inspect.get("Architecture") == architecture,
            "Docker inspection returned the wrong image platform")
    require(((inspect.get("Config") or {}).get("Labels") or {}).get("org.opencontainers.image.revision") == report["head_sha"],
            "Per-platform image revision differs from the source revision")
    record = {"platform": platform_name, "image_id": inspect.get("Id"), "status": "failed"}
    report["platforms"].append(record)
    name = "ogygia-source-" + run_id + "-" + architecture
    container = None
    remote = "/tmp/ogygia-corresponding-source-" + run_id
    try:
        created = docker(["create", "--name", name, "--platform", platform_name, "--pull=never", "--user", "0",
            "--workdir", "/tmp", "--no-healthcheck", "--label", "org.ogygia.source-collector.run=" + run_id,
            "--entrypoint", "python", image, "-c", CONTAINER_PROGRAM, remote, architecture], log=log)
        container = created.stdout.decode().strip()
        require(re.fullmatch(r"[0-9a-f]{64}", container), "Docker did not return an owned container ID")
        execution = docker(["start", "--attach", container], log=log, timeout=5400, allow_failure=True)
        copied = docker(["cp", container + ":" + remote + "/.", str(platform_root)], log=log, allow_failure=True)
        require(copied.returncode == 0, "Could not retain source inventory and download evidence from owned container")
        result = json.loads((platform_root / "source-status.json").read_text(encoding="utf-8"))
        record.update(result)
        # Move only owned archives, deduplicating identical platform sources.
        deduplicate_sources(platform_root, root)
        return execution.returncode == 0 and result.get("status") == "passed"
    finally:
        if container is None or not re.fullmatch(r"[0-9a-f]{64}", container):
            # A timed-out create may have succeeded in Docker. Recover only the
            # UUID name carrying this run's exact ownership label, never a peer.
            lookup = docker(["container", "inspect", name], allow_failure=True)
            if lookup.returncode == 0:
                existing = json.loads(lookup.stdout)[0]
                labels = (existing.get("Config") or {}).get("Labels") or {}
                require(labels.get("org.ogygia.source-collector.run") == run_id,
                        "Container name is not owned by this source-collection run")
                container = existing.get("Id")
        if container is not None and re.fullmatch(r"[0-9a-f]{64}", container):
            removed = docker(["rm", "--force", "--volumes", container], log=log, allow_failure=True)
            record["owned_container_removed"] = removed.returncode == 0
            require(removed.returncode == 0, "Could not remove the exact owned source-collection container")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Already loaded local multiarchitecture candidate; never pulled")
    parser.add_argument("--output", required=True, type=Path, help="Fresh directory below this repository's .build")
    parser.add_argument("--commit", help="Required full OCI source revision, when supplied")
    args = parser.parse_args()
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/@:-]*", args.image), "Invalid local image reference")
    require(args.commit is None or re.fullmatch(r"[0-9a-f]{40}", args.commit), "--commit must be a full source SHA")
    root = args.output.resolve()
    require(root.is_relative_to(REPO / ".build") and root != REPO / ".build", "Output must be a fresh directory below repository .build")
    root.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    report = {"status": "failed", "image_reference": args.image, "expected_commit": args.commit,
              "platforms": [], "files": [], "collector_sha256": file_hash(Path(__file__)),
              "scope": "Exact installed Debian sources/patches/copyrights, installed Python sdists and CPython source; application source is bundled separately"}
    try:
        report.update(image_identity(args.image, args.commit))
        run_id = uuid.uuid4().hex
        outcomes = [collect_platform(args.image, platform_name, root, run_id, report) for platform_name in PLATFORMS]
        require(all(outcomes), "Exact corresponding-source collection failed; inspect each platform's source-status.json and private logs")
        sources = {}
        for platform in report["platforms"]:
            for ecosystem, field in (("debian", "debian_sources"), ("pypi", "python_sources")):
                for source in platform[field]:
                    key = (ecosystem, source["name"], source["version"])
                    sources.setdefault(key, {"ecosystem": ecosystem, "name": source["name"], "version": source["version"],
                                             "platforms": []})["platforms"].append(platform["platform"])
        report["source_inventory"] = [sources[key] for key in sorted(sources)]
        report["status"] = "passed"
    except Exception as error:
        report["error_type"] = type(error).__name__
        report["error"] = str(error) if isinstance(error, CollectionFailure) else "Source collection error; inspect per-platform status and private logs"
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.suffix != ".log" and path.name != "sources-result.json":
                report["files"].append({"path": path.relative_to(root).as_posix(), "bytes": path.stat().st_size, "sha256": file_hash(path)})
        report["private_logs"] = [path.relative_to(root).as_posix() for path in sorted(root.rglob("*.log"))]
        (root / "sources-result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps({key: report[key] for key in ("status", "image_reference", "elapsed_seconds")}))
        print("Source receipt: " + str(root / "sources-result.json"))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
