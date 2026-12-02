#!/usr/bin/env python3
"""Repack Microsoft's ONNX Runtime from its NuGet package into the per-platform
archives Auto Seek downloads, in the same layout as Microsoft's GitHub release
archives (onnxruntime-<platform>-<version>/lib/..., LICENSE,
ThirdPartyNotices.txt), so the "members" in RUNTIMES stay as they were.

Microsoft's GitHub repository, and with it the release archives, has been
unavailable since November 2026; the NuGet package carries the same native
builds. The package is checked against the SHA-512 NuGet's catalog publishes.

The archives are byte-for-byte reproducible (fixed timestamps and owners), so
anyone can rebuild them and compare against the pinned sha256 in RUNTIMES.

    python3 scripts/package_ort_runtime.py OUT_DIR

prints each archive's sha256 and size for RUNTIMES in auto-seek/auto_seek.py.
"""

import base64
import gzip
import hashlib
import io
import os
import sys
import tarfile
import urllib.request
import zipfile

VERSION = "1.31.1"
NUPKG = (
    "https://api.nuget.org/v3-flatcontainer/microsoft.ml.onnxruntime/"
    f"{VERSION}/microsoft.ml.onnxruntime.{VERSION}.nupkg"
)
# From https://api.nuget.org/v3/catalog0/data/2026.10.28.13.17.47/microsoft.ml.onnxruntime.1.31.1.json
NUPKG_SHA512 = "QvE8+JyhEccfOL7Oz1m+cSXZGYd4QK7/BtsdoCan0eaF2qqgOSVDV/H7hN5D5JJGesJ5vINCDLDVdHLnO0xjJw=="

# archive name -> (NuGet runtime folder, library in the package, name under lib/)
PLATFORMS = {
    f"onnxruntime-linux-x64-{VERSION}.tgz": (
        "linux-x64", "libonnxruntime.so", f"libonnxruntime.so.{VERSION}"),
    f"onnxruntime-linux-aarch64-{VERSION}.tgz": (
        "linux-arm64", "libonnxruntime.so", f"libonnxruntime.so.{VERSION}"),
    f"onnxruntime-osx-arm64-{VERSION}.tgz": (
        "osx-arm64", "libonnxruntime.dylib", f"libonnxruntime.{VERSION}.dylib"),
    f"onnxruntime-win-x64-{VERSION}.zip": ("win-x64", "onnxruntime.dll", "onnxruntime.dll"),
    f"onnxruntime-win-arm64-{VERSION}.zip": ("win-arm64", "onnxruntime.dll", "onnxruntime.dll"),
}  # fmt: skip
NOTICES = ("LICENSE", "ThirdPartyNotices.txt")
EPOCH = 1792713600  # 2026-10-23, the build date in the package; any fixed value works


def fetch_package(cache: str) -> bytes:
    if os.path.isfile(cache):
        with open(cache, "rb") as source:
            data = source.read()
    else:
        with urllib.request.urlopen(NUPKG, timeout=300) as response:
            data = response.read()
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
    if digest != NUPKG_SHA512:
        sys.exit(f"{NUPKG} doesn't match the SHA-512 in NuGet's catalog")
    with open(cache, "wb") as out:
        out.write(data)
    return data


def tgz(files: dict[str, bytes], mode: dict[str, int]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as bundle:
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(files[name]), EPOCH, mode[name]
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            bundle.addfile(info, io.BytesIO(files[name]))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=9, mtime=0) as packed:
        packed.write(raw.getvalue())
    return out.getvalue()


def zipped(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2026, 10, 23, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            bundle.writestr(info, files[name])
    return out.getvalue()


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    out_dir = sys.argv[1]
    os.makedirs(out_dir, exist_ok=True)
    package = zipfile.ZipFile(io.BytesIO(fetch_package(os.path.join(out_dir, "ort.nupkg"))))
    notices = {name: package.read(name) for name in NOTICES}
    for archive, (rid, library, renamed) in PLATFORMS.items():
        root = archive.removesuffix(".tgz").removesuffix(".zip")
        files = {f"{root}/lib/{renamed}": package.read(f"runtimes/{rid}/native/{library}")}
        files |= {f"{root}/{name}": data for name, data in notices.items()}
        if archive.endswith(".zip"):
            data = zipped(files)
        else:
            data = tgz(files, {name: 0o755 if "/lib/" in name else 0o644 for name in files})
        with open(os.path.join(out_dir, archive), "wb") as out:
            out.write(data)
        print(f"{archive}  sha256={hashlib.sha256(data).hexdigest()}  size={len(data)}")


if __name__ == "__main__":
    main()
