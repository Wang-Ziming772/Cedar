"""Offline consistency checks against the published acceptance manifest.

The local manifest detects drift between artifacts. It is not a signature.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def file_digest(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"Missing regular file: {path.name}")
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def suite_fingerprint(root: Path) -> dict:
    names = sorted(
        p.relative_to(root).as_posix() for p in root.glob("tests/**/*.py") if p.is_file()
    )
    digest = hashlib.sha256()
    for name in names:
        data = (root / name).read_bytes().replace(b"\r\n", b"\n")
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return {"sha256": digest.hexdigest(), "count": len(names)}


def check_results(directory: Path, hashes: dict[str, str]) -> None:
    actual = {p.name for p in directory.iterdir() if p.name != "release.json"}
    if not hashes or actual != set(hashes):
        raise ValueError("Public result file list differs from the manifest.")
    for name in sorted(actual):
        if file_digest(directory / name) != hashes[name]:
            raise ValueError(f"Public result changed: {name}")


def verify(root: Path) -> None:
    directory = root / "evals/papers/results"
    manifest = json.loads((directory / "release.json").read_bytes())
    check_results(directory, manifest["results_sha256"])
    print("Public receipts checked:", len(manifest["results_sha256"]))


if __name__ == "__main__":
    verify(ROOT)
