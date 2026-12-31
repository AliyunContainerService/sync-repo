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

REPO = "kubernetes-sigs/minikube-preloads"
SCHEMA = "v18"
PAGE_SIZE = 100
API = f"https://api.github.com/repos/{REPO}/releases"
DOWNLOAD = f"https://github.com/{REPO}/releases/download/{SCHEMA}"
LOCAL_ROOT = Path("/mnt/data/minikube-preloaded-volume-tarballs")
OSS_ROOT = "oss:kubernetes/minikube/minikube-preloaded-volume-tarballs"
TARBALL = re.compile(
    rf"preloaded-images-k8s-{SCHEMA}-(v[0-9]+\.[0-9]+\.[0-9]+)"
    r"-[a-z][a-z0-9-]*-[a-z0-9]+-(?:amd64|arm64)\.tar\.lz4"
)
WRAPPER = [
    "/usr/bin/python3", "-I",
    "/root/.sync-kubernetes-release/ecs-oss-credentials.py", "--rclone",
]


class Asset(NamedTuple):
    version: str
    name: str
    size: int
    sha256: str


def fetch(url, limit, output=None):
    argv = [
        "curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", "10", "--max-time", "7200" if output else "40",
        "--max-filesize", str(limit),
    ]
    if output:
        argv += [
            "--location", "--proto-redir", "=https", "--max-redirs", "4", "--retry", "2",
            "--output", str(output),
        ]
    else:
        argv += ["--header", "Accept: application/vnd.github+json"]
    return subprocess.run(argv + [url], stdout=subprocess.PIPE, check=True).stdout


def asset_pages():
    release = json.loads(fetch(f"{API}/tags/{SCHEMA}", 8 * 1024 * 1024))
    if not isinstance(release, dict) or release.get("tag_name") != SCHEMA or release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError(f"Expected a public release for {SCHEMA}")
    release_id = release.get("id")
    if type(release_id) is not int or release_id <= 0:
        raise ValueError(f"Missing GitHub release ID for {SCHEMA}")
    seen = set()
    for page in count(1):
        rows = json.loads(fetch(f"{API}/{release_id}/assets?per_page={PAGE_SIZE}&page={page}", 2 * 1024 * 1024))
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            raise ValueError(f"Invalid GitHub assets page {page}")
        for row in rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int or not isinstance(row.get("name"), str):
                raise ValueError(f"Invalid GitHub asset on page {page}")
            if row["id"] in seen:
                raise ValueError(f"Repeated GitHub asset on page {page}; retry after the release listing stabilizes")
            seen.add(row["id"])
            yield row
        if len(rows) < PAGE_SIZE:
            return


def minimum_version():
    match = re.fullmatch(r"v([0-9]+)\.([0-9]+)\.([0-9]+)", os.environ.get("MINIKUBE_VERSION_FROM", ""))
    if not match:
        raise ValueError("Set MINIKUBE_VERSION_FROM to a stable version such as v1.38.0")
    return tuple(map(int, match.groups()))


def inventory(floor):
    assets = {}
    for row in asset_pages():
        name = row["name"]
        match = TARBALL.fullmatch(name)
        if not match or row.get("state") != "uploaded":
            continue
        version = match.group(1)
        if tuple(map(int, version[1:].split("."))) < floor:
            continue
        digest, size = row.get("digest"), row.get("size")
        if type(size) is not int or size <= 0 or not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
            raise ValueError(f"Missing size or SHA-256 for {name}")
        if name in assets:
            raise ValueError(f"Duplicate asset name: {name}")
        assets[name] = Asset(version, name, size, digest.split(":", 1)[1])
    return sorted(assets.values())


def verified(path, asset):
    if path.stat().st_size != asset.size:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == asset.sha256


def download_archive(asset):
    schema_dir = LOCAL_ROOT / SCHEMA
    directory = schema_dir / asset.version
    archive = directory / asset.name
    if any(path.is_symlink() for path in (LOCAL_ROOT, schema_dir, directory, archive)):
        raise ValueError(f"Refusing symlink in preload path: {archive}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if archive.exists():
        if not archive.is_file() or not verified(archive, asset):
            raise ValueError(f"Existing local archive does not match GitHub; not replaced: {archive}")
        print(f"REUSE {archive}", flush=True)
        return archive
    if shutil.disk_usage(directory).free < asset.size:
        raise OSError(f"Not enough space under {directory} for {asset.size:,} bytes")
    with tempfile.TemporaryDirectory(prefix=".preload-", dir=directory) as temporary:
        partial = Path(temporary) / asset.name
        url = f"{DOWNLOAD}/{asset.name}"
        print(f"DOWNLOAD {url} -> {archive}", flush=True)
        fetch(url, asset.size, partial)
        if not verified(partial, asset):
            raise ValueError(f"Size or SHA-256 mismatch for {asset.name}")
        os.link(partial, archive)
    return archive


def rclone(*args, **kwargs):
    return subprocess.run(
        WRAPPER + ["--s3-no-check-bucket", *args],
        env={"HOME": "/root", "PATH": "/usr/bin:/bin"},
        **kwargs,
    )


def oss_directory(version):
    return f"{OSS_ROOT}/{SCHEMA}/{version}"


def pending_uploads(assets):
    inventories, pending = {}, []
    for asset in assets:
        directory = oss_directory(asset.version)
        if directory not in inventories:
            result = rclone(
                "lsjson", "--files-only", "--no-mimetype", "--no-modtime", directory,
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode not in (0, 3):
                raise RuntimeError(f"Cannot list OSS {directory} (rclone exit {result.returncode})")
            rows = json.loads(result.stdout) if result.returncode == 0 else []
            inventories[directory] = {row["Path"]: row["Size"] for row in rows}
        existing = inventories[directory]
        if asset.name not in existing:
            pending.append(asset)
        elif existing[asset.name] != asset.size:
            raise ValueError(f"Refusing to replace existing OSS object with a different size: {directory}/{asset.name}")
        else:
            print(f"SKIP existing same-size object: {directory}/{asset.name}", flush=True)
    return pending


def main():
    try:
        assets = inventory(minimum_version())
        local = {asset.name: download_archive(asset) for asset in assets}
        pending = pending_uploads(assets)
        total = sum(asset.size for asset in pending)
        print(f"{len(pending)} preloads to upload, {total:,} bytes ({total / 1024**3:.2f} GiB)", flush=True)
        for asset in pending:
            target = f"{oss_directory(asset.version)}/{asset.name}"
            print(f"UPLOAD {local[asset.name]} -> {target}", flush=True)
            rclone(
                "copyto", "--immutable", "--checksum", "--no-update-modtime", "--s3-acl=public-read",
                str(local[asset.name]), target, check=True,
            )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
