"""Back up stopped Cedar state, verify it, or restore it into a new directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile


def checksum(stream) -> str:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def sqlite_copy(source: Path, destination: Path) -> None:
    import contextlib

    with (
        contextlib.closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src,
        contextlib.closing(sqlite3.connect(destination)) as dst,
    ):
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError(f"Invalid SQLite backup: {source.name}")


def backup(root: Path, destination: Path, db_path: Path | None = None) -> None:
    root = root.resolve(strict=True)
    source_db = (db_path or (root / "app.db")).resolve(strict=True)
    destination = destination.resolve()
    if destination.exists() or destination.is_relative_to(root):
        raise ValueError("Choose a new archive path outside the data directory.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staging = Path(temp)
        archive = staging / "state.zip"
        files = {"app.db": source_db}
        sparse_db = root / "search-fts5.sqlite3"
        if sparse_db.is_symlink():
            raise ValueError("Linked FTS5 database path.")
        if sparse_db.is_file():
            files[sparse_db.name] = sparse_db
        for directory in ("checkpoints", "files", "bm25", "qdrant"):
            base = root / directory
            for path in sorted(base.rglob("*")):
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    raise ValueError(f"Linked data path: {path.name}")
                sidecar = directory == "checkpoints" and path.name.endswith(
                    (".db-wal", ".db-shm", ".db-journal")
                )
                if path.is_file() and not sidecar:
                    files[path.relative_to(root).as_posix()] = path
        hashes = {}
        with ZipFile(archive, "x", compression=ZIP_DEFLATED, compresslevel=1) as bundle:
            for name, path in files.items():
                if name in {"app.db", sparse_db.name} or (
                    name.startswith("checkpoints/") and path.suffix == ".db"
                ):
                    target = staging / ("sqlite-" + str(len(hashes)) + ".db")
                    sqlite_copy(path, target)
                    path = target
                with path.open("rb") as source:
                    hashes[name] = checksum(source)
                bundle.write(path, name)
            bundle.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "format": 1,
                        "created_at": datetime.now(UTC).isoformat(),
                        "sha256": hashes,
                    },
                    sort_keys=True,
                ),
            )
        verify(archive)
        # A concurrent caller cannot replace another verified backup.
        with archive.open("rb") as source, destination.open("xb") as output:
            try:
                shutil.copyfileobj(source, output)
            except BaseException:
                output.close()
                destination.unlink(missing_ok=True)
                raise


def verify(archive: Path) -> dict:
    with ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
        hashes = manifest["sha256"]
        names = bundle.namelist()
        if (
            manifest.get("format") != 1
            or "app.db" not in hashes
            or len(names) != len(set(names))
            or set(names) != set(hashes) | {"manifest.json"}
        ):
            raise ValueError("Incomplete or inconsistent backup manifest.")
        for name, expected in hashes.items():
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
                raise ValueError("Invalid archive member.")
            with bundle.open(name) as source:
                if checksum(source) != expected:
                    raise ValueError(f"Hash mismatch: {name}")
    return manifest


def restore(archive: Path, root: Path) -> None:
    manifest = verify(archive)
    root = root.resolve()
    if root.exists():
        raise ValueError("Restore requires a new destination directory.")
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        target = Path(temp) / "data"
        target.mkdir()
        with ZipFile(archive) as bundle:
            for name in manifest["sha256"]:
                destination = target / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(name) as source, destination.open("xb") as output:
                    shutil.copyfileobj(source, output)
        os.rename(target, root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("backup", help="Stop API and Qdrant before backing up state.")
    make.add_argument("data_dir", type=Path)
    make.add_argument("archive", type=Path)
    make.add_argument("--database", type=Path, help="Business database if outside DATA_DIR.")
    check = sub.add_parser("verify")
    check.add_argument("archive", type=Path)
    unpack = sub.add_parser("restore")
    unpack.add_argument("archive", type=Path)
    unpack.add_argument("data_dir", type=Path)
    args = parser.parse_args()
    if args.command == "backup":
        backup(args.data_dir, args.archive, args.database)
    elif args.command == "verify":
        verify(args.archive)
    else:
        restore(args.archive, args.data_dir)
    print("OK")
