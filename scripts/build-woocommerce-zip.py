#!/usr/bin/env python3
"""Build the WordPress-installable WooCommerce plugin ZIP deterministically.

Reads plugins/woocommerce-kasgate-pay/ and writes
apps/web/public/downloads/woocommerce-kasgate-pay.zip with a single top-level
folder kasgate-pay-for-woocommerce/. Development files (the tests/ directory,
dotfiles, caches) are left out. Every entry is sorted, stamped with a fixed
timestamp, stored without compression metadata that varies between runs, and
given fixed POSIX permissions (0755 for directories, 0644 for files), so
rebuilding from the same source produces a byte-for-byte identical archive.

Usage:
    python3 scripts/build-woocommerce-zip.py            # build the ZIP
    python3 scripts/build-woocommerce-zip.py --check    # verify the committed ZIP is current
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import zipfile
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIR = REPO_ROOT / "plugins" / "woocommerce-kasgate-pay"
OUTPUT_PATH = REPO_ROOT / "apps" / "web" / "public" / "downloads" / "woocommerce-kasgate-pay.zip"
TOP_LEVEL = "kasgate-pay-for-woocommerce"
MAIN_PLUGIN_FILE = "kasgate-pay-for-woocommerce.php"

FIXED_TIMESTAMP = (2026, 1, 1, 0, 0, 0)
DIR_MODE = 0o755
FILE_MODE = 0o644

EXCLUDED_DIR_NAMES = {"tests", "node_modules", "vendor", "__pycache__", ".git"}
EXCLUDED_FILE_NAMES = {".DS_Store", "Thumbs.db", "composer.json", "composer.lock", "phpunit.xml", "phpunit.xml.dist"}
EXCLUDED_SUFFIXES = {".log", ".bak", ".swp", ".pyc"}


def _is_excluded(rel: PurePosixPath) -> bool:
    parts = rel.parts
    if any(part.startswith(".") or part in EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1]
    if name.startswith(".") or name in EXCLUDED_FILE_NAMES:
        return True
    return rel.suffix in EXCLUDED_SUFFIXES


def collect_entries(source: Path) -> tuple[list[PurePosixPath], list[PurePosixPath]]:
    """Return (directories, files) relative to source, sorted, excluding dev files."""
    dirs: set[PurePosixPath] = set()
    files: list[PurePosixPath] = []
    for root, dirnames, filenames in os.walk(source, followlinks=False):
        root_path = Path(root)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and d not in EXCLUDED_DIR_NAMES and not (root_path / d).is_symlink()
        )
        for d in dirnames:
            dirs.add(PurePosixPath((root_path / d).relative_to(source).as_posix()))
        for name in sorted(filenames):
            path = root_path / name
            if path.is_symlink() or not path.is_file():
                raise SystemExit(f"refusing non-regular file: {path}")
            rel = PurePosixPath(path.relative_to(source).as_posix())
            if _is_excluded(rel):
                continue
            files.append(rel)
            for parent in rel.parents:
                if str(parent) != ".":
                    dirs.add(parent)
    if PurePosixPath(MAIN_PLUGIN_FILE) not in files:
        raise SystemExit(f"main plugin file {MAIN_PLUGIN_FILE} not found in {source}")
    return sorted(dirs), sorted(files)


def build_zip_bytes(source: Path = SOURCE_DIR) -> bytes:
    dirs, files = collect_entries(source)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        names: list[tuple[str, PurePosixPath | None]] = [(f"{TOP_LEVEL}/", None)]
        names += [(f"{TOP_LEVEL}/{d.as_posix()}/", None) for d in dirs]
        names += [(f"{TOP_LEVEL}/{f.as_posix()}", f) for f in files]
        for arcname, rel in sorted(names, key=lambda item: item[0]):
            if ".." in PurePosixPath(arcname).parts or arcname.startswith("/"):
                raise SystemExit(f"unsafe archive path: {arcname}")
            info = zipfile.ZipInfo(arcname, date_time=FIXED_TIMESTAMP)
            info.create_system = 3  # Unix, so external_attr carries POSIX permissions.
            if rel is None:
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = ((0o040000 | DIR_MODE) << 16) | 0x10
                zf.writestr(info, b"")
            else:
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (0o100000 | FILE_MODE) << 16
                zf.writestr(info, (source / rel).read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return buffer.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="exit non-zero if the committed ZIP differs from a fresh build")
    parser.add_argument("--output", type=Path, default=OUTPUT_PATH, help="output ZIP path")
    args = parser.parse_args(argv)

    data = build_zip_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if args.check:
        if not args.output.exists() or args.output.read_bytes() != data:
            print(f"{args.output} is out of date; rerun {Path(__file__).name}", file=sys.stderr)
            return 1
        print(f"{args.output} is up to date (sha256 {digest})")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_name(args.output.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, args.output)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        count = len(zf.infolist())
    print(f"wrote {args.output} ({count} entries, {len(data)} bytes, sha256 {digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
