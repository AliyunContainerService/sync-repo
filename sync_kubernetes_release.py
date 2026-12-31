#!/usr/bin/env python3
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from itertools import count
from pathlib import Path
from typing import NamedTuple

GCS = "https://storage.googleapis.com/minikube"
GITHUB_REPO = "kubernetes/minikube"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases"
GITHUB_FROM = (1, 40, 0)
ISO_ROOT = Path("/mnt/data/iso")
OSS_ISO = "oss:kubernetes/minikube/iso"
MANIFESTS = ("releases.json", "releases-beta.json", "releases-v2.json", "releases-beta-v2.json")
VERSION = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
ISO_NAME = re.compile(r"minikube-(v[0-9]+\.[0-9]+\.[0-9]+)-(?:amd64|arm64)\.iso")
ENV = {"HOME": "/root", "PATH": "/usr/bin:/bin"}
PUBLIC_RCLONE = ["/usr/bin/rclone", "--config", "/dev/null", "--gcs-anonymous"]
OSS_RCLONE = [
    "/usr/bin/python3", "-I", "/root/.sync-kubernetes-release/ecs-oss-credentials.py", "--rclone",
    "--s3-no-check-bucket",
]


class Iso(NamedTuple):
    name: str
    size: int
    url: str
    sidecar: bool
    digest: str = ""


def version_tuple(label):
    match = VERSION.fullmatch(label)
    return tuple(map(int, match.groups())) if match else ()


def minimum_version():
    floor = version_tuple(os.environ.get("MINIKUBE_VERSION_FROM", ""))
    if not floor:
        raise ValueError("Set MINIKUBE_VERSION_FROM to a stable version such as v1.38.0")
    return floor


def fetch(url, limit, output=None):
    argv = [
        "curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", "10", "--max-time", "7200" if output else "40",
        "--max-filesize", str(limit), "--location", "--proto-redir", "=https", "--max-redirs", "4",
    ]
    if output:
        argv += ["--retry", "2", "--output", str(output)]
    return subprocess.run(argv + [url], stdout=subprocess.PIPE, check=True).stdout


def sync_minikube_indexes():
    with tempfile.TemporaryDirectory(prefix="minikube-index-") as temporary:
        for name in MANIFESTS:
            data = fetch(f"{GCS}/{name}", 4 * 1024 * 1024)
            json.loads(data)
            src = Path(temporary) / name
            src.write_bytes(data)
            subprocess.run([
                "/usr/local/bin/ossutil", "cp", "-f", str(src), f"oss://kubernetes/minikube/{name}",
            ], env=ENV, check=True)


def sync_kubernetes_indexes():
    subprocess.run(PUBLIC_RCLONE + [
        "copy", ":gcs:kubernetes-release/release", "/mnt/data/release", "--max-depth", "1",
        "--include", "/*.txt", "--include", "/*.json",
    ], env=ENV, check=True)


def gcs_inventory(floor):
    result = subprocess.run(PUBLIC_RCLONE + [
        "lsjson", ":gcs:minikube/iso", "--files-only", "--no-mimetype", "--no-modtime", "--max-depth", "1",
    ], env=ENV, capture_output=True, check=True, timeout=120)
    size_by_name = {row["Path"]: row["Size"] for row in json.loads(result.stdout)}
    for name, size in sorted(size_by_name.items()):
        match = ISO_NAME.fullmatch(name)
        if match and floor <= version_tuple(match.group(1)) < GITHUB_FROM:
            if size <= 0 or not size_by_name.get(name + ".sha256"):
                raise ValueError(f"Missing GCS ISO or checksum: {name}")
            yield Iso(name, size, f"{GCS}/iso/{name}", True)


def github_releases():
    seen = set()
    for page in count(1):
        rows = json.loads(fetch(f"{GITHUB_API}?per_page=30&page={page}", 8 * 1024 * 1024))
        if not isinstance(rows, list) or len(rows) > 30:
            raise ValueError(f"Invalid GitHub release page {page}")
        for row in rows:
            identifier = row.get("id")
            if type(identifier) is not int or identifier in seen:
                raise ValueError(f"Invalid or repeated GitHub release on page {page}")
            seen.add(identifier)
            yield row
        if len(rows) < 30:
            return


def github_inventory(floor):
    for release in github_releases():
        tag = release.get("tag_name", "")
        if version_tuple(tag) < max(floor, GITHUB_FROM) or release.get("draft") is not False or release.get("prerelease") is not False:
            continue
        assets = {row["name"]: row for row in release["assets"] if row.get("state") == "uploaded"}
        for name, row in sorted(assets.items()):
            match = ISO_NAME.fullmatch(name)
            if not match or match.group(1) != tag:
                continue
            size = row.get("size")
            digest = row.get("digest")
            if type(size) is not int or size <= 0 or (digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest))):
                raise ValueError(f"Invalid GitHub size or digest: {name}")
            sidecar = name + ".sha256" in assets
            if not digest and not sidecar:
                raise ValueError(f"Missing SHA-256: {name}")
            url = f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/{name}"
            yield Iso(name, size, url, sidecar, digest[7:] if digest else "")


def inventory(floor):
    legacy = list(gcs_inventory(floor)) if floor < GITHUB_FROM else []
    return legacy + list(github_inventory(floor))


def checksum(iso):
    expected = iso.digest.encode("ascii")
    raw = fetch(iso.url + ".sha256", 256) if iso.sidecar else expected + b"\n"
    digest = raw.strip().lower()
    if not re.fullmatch(rb"[0-9a-f]{64}", digest) or (expected and digest != expected):
        raise ValueError(f"Invalid or conflicting SHA-256: {iso.name}")
    return digest, raw


def verified(file, size, expected):
    if file.stat().st_size != size:
        return False
    digest = hashlib.sha256()
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().encode("ascii") == expected


def cache_iso(iso):
    expected, checksums = checksum(iso)
    archive = ISO_ROOT / iso.name
    sidecar = ISO_ROOT / (iso.name + ".sha256")
    if any(path.is_symlink() for path in (ISO_ROOT, archive, sidecar)):
        raise ValueError(f"Refusing a symlink in the ISO path: {archive}")
    ISO_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if archive.exists() and (not archive.is_file() or not verified(archive, iso.size, expected)):
        raise ValueError(f"Existing ISO does not match upstream; not replaced: {archive}")
    if sidecar.exists() and (not sidecar.is_file() or sidecar.stat().st_size != len(checksums) or sidecar.read_bytes() != checksums):
        raise ValueError(f"Existing checksum does not match upstream; not replaced: {sidecar}")
    if archive.exists() and sidecar.exists():
        return archive, sidecar
    with tempfile.TemporaryDirectory(prefix=".iso-", dir=ISO_ROOT) as temporary:
        if not archive.exists():
            if shutil.disk_usage(ISO_ROOT).free < iso.size:
                raise OSError(f"Not enough space for {archive}")
            partial = Path(temporary) / archive.name
            print(f"DOWNLOAD {iso.url} -> {archive}", flush=True)
            fetch(iso.url, iso.size, partial)
            if not verified(partial, iso.size, expected):
                raise ValueError(f"Size or SHA-256 mismatch: {iso.name}")
            os.link(partial, archive)
        if not sidecar.exists():
            partial = Path(temporary) / sidecar.name
            partial.write_bytes(checksums)
            os.link(partial, sidecar)
    return archive, sidecar


def sync_isos(floor):
    for iso in inventory(floor):
        for path in cache_iso(iso):
            subprocess.run(OSS_RCLONE + [
                "copyto", "--immutable", "--checksum", "--no-update-modtime", "--s3-acl=public-read",
                str(path), f"{OSS_ISO}/{path.name}",
            ], env=ENV, check=True)


def main():
    try:
        floor = minimum_version()
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    failed = False
    for action, args in ((sync_minikube_indexes, ()), (sync_kubernetes_indexes, ()), (sync_isos, (floor,))):
        try:
            action(*args)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"{action.__name__}: {error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
