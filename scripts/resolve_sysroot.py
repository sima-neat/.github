#!/usr/bin/env python3
"""Resolve a Modalix firmware identity to an exact mirrored APT platform receipt."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import time
from urllib.error import URLError
from urllib.request import urlopen

MIRROR = "https://debian.neat.sima.ai"
# Official releases are published here, not on the development mirror above.
# This repository serves Packages.gz only at its plain path (no by-hash).
OFFICIAL_REPOSITORY = "https://repo.sima.ai/elxr/deb/release"
PACKAGE = "simaai-palette-modalix"
INDEX = "non-free/binary-arm64/Packages.gz"


def firmware_identity(value: str) -> tuple[str, str, str]:
    match = re.fullmatch(r"(3\.[0-9]+\.[0-9]+)_(master|develop)_B([1-9][0-9]*)", value)
    if not match:
        raise ValueError("elxr_version must be 3.<minor>.<patch>_master_B<build> or 3.<minor>.<patch>_develop_B<build>")
    return match.groups()


def manifest_selection(data: dict) -> tuple[str | None, str | None]:
    if not isinstance(data, dict):
        raise ValueError("dependency manifest must be a JSON object")
    firmware = data.get("elxr_version")
    legacy = data.get("sysroot-version")
    if firmware is not None:
        if not isinstance(firmware, str):
            raise ValueError("elxr_version must be a string")
        base, _, _ = firmware_identity(firmware)
        if data.get("platform-version") != base:
            raise ValueError("elxr_version and platform-version disagree")
        if legacy is not None:
            raise ValueError("remove deprecated sysroot-version when setting elxr_version")
        sdk = data.get("sdk", {})
        if not isinstance(sdk, dict):
            raise ValueError("sdk must be a JSON object")
        if "sysroot-version" in sdk:
            pin = sdk["sysroot-version"]
            _, branch, _ = firmware_identity(firmware)
            if (branch != "master" or not isinstance(pin, str)
                    or not re.fullmatch(re.escape(base) + r"(?:[-+][0-9A-Za-z.+-]+)?", pin)):
                raise ValueError("sdk.sysroot-version must pin an official release matching master firmware base")
            return firmware, pin
        return firmware, None
    if isinstance(legacy, str) and re.fullmatch(r"3\.0\.0~(?:pre[1-9][0-9]*|git[0-9]{12}\.[0-9a-f]{7,40}-[1-9][0-9]*)", legacy):
        if data.get("platform-version") != "3.0.0":
            raise ValueError("sysroot-version and platform-version disagree")
        return None, legacy
    raise ValueError("manifest requires elxr_version (legacy exact sysroot-version is deprecated)")


def fetch(url: str) -> bytes:
    for attempt in range(3):
        try:
            with urlopen(url, timeout=30) as response:
                data = response.read(16 * 1024 * 1024 + 1)
            if len(data) > 16 * 1024 * 1024:
                raise ValueError("mirror response exceeds 16 MiB")
            return data
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
    raise AssertionError("unreachable")


def index_reference(release: str) -> tuple[str, int]:
    in_sha256 = False
    entries = []
    for line in release.splitlines():
        if not line.startswith(" "):
            in_sha256 = line == "SHA256:"
        elif in_sha256:
            fields = line.split()
            if len(fields) == 3 and fields[2] == INDEX:
                digest, size, _ = fields
                if not re.fullmatch(r"[0-9a-f]{64}", digest) or not size.isdigit():
                    raise ValueError("invalid Packages.gz SHA256 reference")
                entries.append((digest, int(size)))
    if len(entries) != 1:
        raise ValueError("Release must contain exactly one Packages.gz SHA256 reference")
    return entries[0]


def verified_versions(root: str, fetcher, *, by_hash: bool, attempts: int = 3,
                      sleep=time.sleep) -> tuple[str, str, set[str]]:
    """Return the index URL, its SHA256 and every Palette version it lists.

    The Packages.gz bytes must match the size and SHA256 that Release declares.
    A repository without by-hash paths can change Packages.gz between the two
    downloads while it is being republished, so a mismatch there re-reads
    Release and tries again before failing. A by-hash mismatch is never retried.
    """
    for attempt in range(attempts if not by_hash else 1):
        digest, size = index_reference(fetcher(f"{root}/Release").decode())
        index_url = (f"{root}/non-free/binary-arm64/by-hash/SHA256/{digest}" if by_hash
                     else f"{root}/{INDEX}")
        compressed = fetcher(index_url)
        if len(compressed) == size and hashlib.sha256(compressed).hexdigest() == digest:
            break
        if by_hash or attempt == attempts - 1:
            raise ValueError("Packages.gz size or SHA256 does not match Release")
        sleep(5 * (attempt + 1))
    versions = set()
    for record in re.split(r"\n\s*\n", gzip.decompress(compressed).decode()):
        fields = dict(line.split(": ", 1) for line in record.splitlines()
                      if ": " in line and not line[:1].isspace())
        if fields.get("Package") == PACKAGE and fields.get("Architecture") in {"all", "arm64"}:
            versions.add(fields.get("Version", ""))
    return index_url, digest, versions


def resolve_official(firmware: str, pin: str, fetcher=fetch) -> dict:
    """Check that an official release pin is published in the release repository."""
    base, branch, _ = firmware_identity(firmware)
    if branch != "master" or not re.fullmatch(re.escape(base) + r"(?:[-+][0-9A-Za-z.+-]+)?", pin):
        raise ValueError("sdk.sysroot-version must pin an official release matching master firmware base")
    index_url, digest, versions = verified_versions(
        f"{OFFICIAL_REPOSITORY}/dists/agate", fetcher, by_hash=False)
    if pin not in versions:
        raise ValueError(f"official release pin {pin} is not published for {PACKAGE} in {OFFICIAL_REPOSITORY}")
    return {"elxr_version": firmware, "sysroot_version": pin, "channel": "release",
            "package": PACKAGE, "source": "release-sdk-manifest",
            "index_url": index_url, "index_sha256": digest}


def resolve(firmware: str, fetcher=fetch) -> dict:
    base, branch, build = firmware_identity(firmware)
    channel = "pre-release" if branch == "master" else "daily"
    root = f"{MIRROR}/{channel}/dists/agate"
    index_url, digest, versions = verified_versions(root, fetcher, by_hash=True)
    pattern = (rf"{re.escape(base)}~pre{build}" if branch == "master" else
               rf"{re.escape(base)}~git[0-9]{{12}}\.[0-9a-f]{{7,40}}-{build}")
    matches = {version for version in versions if re.fullmatch(pattern, version)}
    if len(matches) != 1:
        raise ValueError(f"expected one {PACKAGE} version for {firmware}, found {len(matches)}")
    return {"elxr_version": firmware, "sysroot_version": matches.pop(),
            "channel": channel, "package": PACKAGE, "index_url": index_url,
            "index_sha256": digest}


def resolve_manifest(data: dict, fetcher=None) -> dict:
    fetcher = fetcher or fetch
    firmware, version = manifest_selection(data)
    if firmware and version:
        # The pin must be published in the official repository. Consumers still
        # verify their installed package inventory and actual firmware identity.
        return resolve_official(firmware, version, fetcher)
    if firmware:
        return resolve(firmware, fetcher)
    if isinstance(data.get("sdk"), dict) and "sysroot-version" in data["sdk"]:
        raise ValueError("official release pins require elxr_version")
    print("::warning::sysroot-version is deprecated; migrate to elxr_version")
    return {"elxr_version": "", "sysroot_version": version, "source": "legacy-manifest"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path("deps/manifest.json"))
    parser.add_argument("--receipt", type=Path, default=Path("sysroot-resolution.json"))
    args = parser.parse_args()
    result = resolve_manifest(json.loads(args.manifest.read_text()))
    args.receipt.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for key in ("elxr_version", "sysroot_version"):
                output.write(f"{key}={result[key]}\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(f"Resolved `{result['elxr_version'] or 'legacy manifest'}` → `{result['sysroot_version']}`.\n")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        raise SystemExit(f"Sysroot resolution failed: {exc}")
