#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from itertools import count
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode
from xml.etree import ElementTree

GCS = "https://storage.googleapis.com/minikube"
DOWNLOAD_ROOT = Path("/mnt/data/releases/download")
OSS = "oss:kubernetes/minikube/releases/download"
NS = "{http://doc.s3.amazonaws.com/2006-03-01}"
GITHUB_REPO = "kubernetes/minikube"
GITHUB_FROM = (1, 40, 0)
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases"
RELEASE = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
TARBALL = re.compile(r"(kicbase-v[0-9]+\.[0-9]+\.[0-9]+)-(amd64|arm64)\.tar")
WRAPPER = [
    "/usr/bin/python3", "-I",
    "/root/.sync-kubernetes-release/ecs-oss-credentials.py", "--rclone",
]


class Archive(NamedTuple):
    tag: str
    key: str
    size: int
    url: str
    digest: bytes = b""


def fetch(url, limit, output=None):
    command = [
        "curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", "10", "--max-time", "7200" if output else "40",
        "--max-filesize", str(limit), "--location", "--proto-redir", "=https", "--max-redirs", "4",
    ]
    if output:
        command += ["--retry", "2", "--output", str(output)]
    result = subprocess.run(command + [url], check=True, stdout=subprocess.PIPE)
    return result.stdout


def listing(prefix, delimiter=None):
    params = {"prefix": prefix, "max-keys": 1000}
    if delimiter:
        params["delimiter"] = delimiter
    limit = 4 * 1024 * 1024
    payload = fetch(f"{GCS}?{urlencode(params)}", limit)
    xml = payload.decode("utf-8")
    if len(payload) > limit or "<!" in xml:
        raise ValueError(f"Unexpected XML markup or listing size for {prefix}")
    root = ElementTree.fromstring(xml)
    if root.findtext(NS + "IsTruncated") != "false":
        raise ValueError(f"Incomplete GCS listing for {prefix}")
    return root


def release_version(tag):
    match = RELEASE.fullmatch(tag)
    return tuple(map(int, match.groups())) if match else ()


def minimum_version():
    floor = release_version(os.environ.get("MINIKUBE_VERSION_FROM", ""))
    if not floor:
        raise ValueError("Set MINIKUBE_VERSION_FROM to a stable version such as v1.38.0")
    return floor


def github_releases(exact):
    if exact:
        yield json.loads(fetch(f"{GITHUB_API}/tags/{exact}", 8 * 1024 * 1024))
        return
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


def github_inventory(floor, exact=None):
    result = []
    for release in github_releases(exact):
        tag = release.get("tag_name", "")
        if release_version(tag) < max(floor, GITHUB_FROM) or release.get("draft") is not False or release.get("prerelease") is not False or (exact and tag != exact):
            continue
        assets = {row["name"]: row for row in release["assets"] if row.get("state") == "uploaded"}
        matches = defaultdict(set)
        for name, row in sorted(assets.items()):
            match = TARBALL.fullmatch(name)
            if not match:
                continue
            size = row.get("size")
            digest = row.get("digest")
            if type(size) is not int or size <= 0 or (digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest))):
                raise ValueError(f"Invalid GitHub size or digest: {tag}/{name}")
            url = f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/{name}"
            checksum = b""
            if name + ".sha256" in assets:
                checksum = fetch(url + ".sha256", 256).strip().lower()
                if not re.fullmatch(rb"[0-9a-f]{64}", checksum):
                    raise ValueError(f"Invalid checksum sidecar: {tag}/{name}")
            if digest:
                official = digest[7:].encode("ascii")
                if checksum and official != checksum:
                    raise ValueError(f"Digest and sidecar disagree: {tag}/{name}")
                checksum = official
            if not checksum:
                raise ValueError(f"Missing SHA-256: {tag}/{name}")
            image, arch = match.groups()
            matches[image].add(arch)
            result.append(Archive(tag, f"releases/{tag}/{name}", size, url, checksum))
        if any(arches != {"amd64", "arm64"} for arches in matches.values()):
            raise ValueError(f"Incomplete amd64/arm64 kicbase pair for {tag}")
    return result


def gcs_inventory(floor, release=None):
    if release:
        tags = [release]
    else:
        tags = []
        root = listing("releases/", "/")
        for item in root.findall(NS + "CommonPrefixes"):
            prefix = item.findtext(NS + "Prefix")
            tag = prefix[len("releases/"):-1]
            if floor <= release_version(tag) < GITHUB_FROM:
                tags.append(tag)
        tags.sort(key=release_version)

    artifacts = []
    for tag in tags:
        prefix = f"releases/{tag}/"
        root = listing(prefix + "kicbase-")
        objects = {
            row.findtext(NS + "Key"): int(row.findtext(NS + "Size"))
            for row in root.findall(NS + "Contents")
        }
        matches = defaultdict(set)
        for key, size in sorted(objects.items()):
            match = TARBALL.fullmatch(key[len(prefix):]) if key.startswith(prefix) else None
            if not match:
                continue
            if size <= 0 or not objects.get(key + ".sha256"):
                raise ValueError(f"Missing checksum or empty archive: {key}")
            image, arch = match.groups()
            matches[image].add(arch)
            artifacts.append(Archive(tag, key, size, f"{GCS}/{key}"))
        if not matches or any(arches != {"amd64", "arm64"} for arches in matches.values()):
            raise ValueError(f"No complete amd64/arm64 kicbase pair under {prefix}")
    return artifacts


def inventory(floor, release=None):
    if release:
        version = release_version(release)
        if not version or version < floor:
            raise ValueError("--release must be stable and at or above MINIKUBE_VERSION_FROM")
        artifacts = (gcs_inventory(floor, release) if version < GITHUB_FROM else github_inventory(floor, release))
        if not artifacts:
            raise ValueError(f"No matching stable release archives for {release}")
        return artifacts
    legacy = gcs_inventory(floor) if floor < GITHUB_FROM else []
    return legacy + github_inventory(floor)


def rclone(*args, **kwargs):
    return subprocess.run(
        WRAPPER + ["--s3-no-check-bucket", *args],
        env={"HOME": "/root", "PATH": "/usr/bin:/bin"},
        **kwargs,
    )


def destination(key):
    return f"{OSS}/{key.split('/', 1)[1]}"


def pending_uploads(artifacts):
    inventories = {}
    pending = []
    for artifact in artifacts:
        tag, key, size = artifact.tag, artifact.key, artifact.size
        if tag not in inventories:
            result = rclone(
                "lsjson", "--files-only", "--no-mimetype", "--no-modtime", f"{OSS}/{tag}",
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode not in (0, 3):
                raise RuntimeError(f"Cannot list OSS for {tag} (rclone exit {result.returncode})")
            rows = [] if result.returncode == 3 else json.loads(result.stdout)
            inventories[tag] = {row["Path"]: row["Size"] for row in rows}
        name = key.rsplit("/", 1)[-1]
        if name not in inventories[tag]:
            pending.append((key, size))
        elif inventories[tag][name] != size:
            raise ValueError(f"Refusing to replace existing OSS object with a different size: {key}")
        else:
            print(f"SKIP existing same-size object: {destination(key)}", flush=True)
    return pending


def archive_matches(archive, size, expected):
    if archive.stat().st_size != size:
        return False
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().encode("ascii") == expected


def download_archive(artifact):
    tag, key, size, url, digest = artifact
    expected = digest or fetch(url + ".sha256", 256).strip().lower()
    if not re.fullmatch(rb"[a-f0-9]{64}", expected):
        raise ValueError(f"Invalid upstream checksum for {key}")
    archive = DOWNLOAD_ROOT / tag / key.rsplit("/", 1)[-1]
    if any(path.is_symlink() for path in (DOWNLOAD_ROOT.parent, DOWNLOAD_ROOT, archive.parent, archive)):
        raise ValueError(f"Refusing symlink in local release path: {archive}")
    archive.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if archive.exists():
        if not archive.is_file() or not archive_matches(archive, size, expected):
            raise ValueError(f"Existing local archive does not match GCS; not replaced: {archive}")
        print(f"REUSE {archive}", flush=True)
        return archive
    if shutil.disk_usage(archive.parent).free < size:
        raise OSError(f"Not enough space under {archive.parent} for {size:,} bytes")
    with tempfile.TemporaryDirectory(prefix=".kicbase-", dir=archive.parent) as directory:
        partial = Path(directory) / archive.name
        print(f"DOWNLOAD {url} -> {archive}", flush=True)
        fetch(url, size, partial)
        if not archive_matches(partial, size, expected):
            raise ValueError(f"Size or SHA-256 mismatch for {key}")
        os.link(partial, archive)
    return archive


def upload(key, archive):
    target = destination(key)
    print(f"UPLOAD {archive} -> {target}", flush=True)
    rclone(
        "copyto", "--immutable", "--checksum", "--no-update-modtime", "--s3-acl=public-read",
        str(archive), target, check=True,
    )


def main():
    parser = argparse.ArgumentParser(description="Mirror Minikube kicbase amd64/arm64 release tars to OSS")
    parser.add_argument("--release", metavar="vMAJOR.MINOR.PATCH", help="limit to one stable release at or above MINIKUBE_VERSION_FROM")
    args = parser.parse_args()
    try:
        artifacts = inventory(minimum_version(), args.release)
        local = {artifact.key: download_archive(artifact) for artifact in artifacts}
        pending = pending_uploads(artifacts)
        total = sum(size for _, size in pending)
        print(f"{len(pending)} tars to upload, {total:,} bytes ({total / 1024**3:.2f} GiB)", flush=True)
        for key, _ in pending:
            upload(key, local[key])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, ElementTree.ParseError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
