"""Verify and package one transport's factory and OTA firmware for GitHub Releases."""

import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from rp2354_artifact import BUILD_MARKER, PARTITIONS_SHA256, load_artifact


def package(build: Path, transport: str, output: Path) -> None:
    partition_table = build / "partitions.bin"
    if hashlib.sha256(partition_table.read_bytes()).hexdigest() != PARTITIONS_SHA256:
        raise ValueError(f"{partition_table}: unexpected flash partition table")

    files = [partition_table]
    builds = set()
    for kind in ("factory", "ota"):
        factory = kind == "factory"
        for tx in range(1, 9):
            image = build / kind / f"fmheadend_rp2354_tx{tx}.bin"
            _, metadata = load_artifact(image, factory=factory)
            if metadata.get("transport") != transport:
                raise ValueError(f"{image}: expected {transport} firmware")
            build_id = bytes.fromhex(metadata["build_id"])
            if build_id in builds:
                raise ValueError(f"{image}: duplicate firmware build ID")
            builds.add(build_id)
            elf = image.with_suffix(".elf")
            if BUILD_MARKER + build_id not in elf.read_bytes():
                raise ValueError(f"{elf}: missing matching firmware identity")
            files.extend((image, image.with_suffix(".bin.json"), elf))

    temporary = output.with_suffix(".zip.tmp")
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for path in files:
                archive.write(path, path.relative_to(build).as_posix())
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"{output}: verified {len(builds)} {transport} firmware images")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("transport", choices=("uart", "i2c"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(args.build, args.transport, args.output)


if __name__ == "__main__":
    main()
