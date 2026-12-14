"""Build and verify Cedar's Windows source and read-only recovery packages."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import tomllib
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
TOP_LEVEL = {
    ".env.example",
    "CHANGELOG.md",
    "CONFIGURATION.md",
    "README.md",
    "alembic.ini",
    "pyproject.toml",
    "uv.lock",
    "assets/cedar-shortcut.ico",
    "config/qdrant/production.yaml",
    "docs/cedar-research-guide.md",
    "docs/images/cedar-experiment-source.png",
    "docs/images/cedar-version-review.png",
    "evals/papers/results/index.html",
    "desktop/index.html",
    "desktop/package.json",
    "desktop/package-lock.json",
    "desktop/tsconfig.json",
    "desktop/vite.config.ts",
    "launcher/ReleaseVersion.cs",
    "launcher/Cedar.Launcher.Tests/CedarLauncherCoreTests.cs",
    "tests/fixtures/workbench/manual-new.md",
    "tests/fixtures/workbench/manual-old.md",
    "tests/fixtures/workbench/sqlite3-new.md",
    "tests/fixtures/workbench/sqlite3-old.md",
}
DIRECTORIES = {
    "alembic": {".py", ".mako"},
    "app": {".py"},
    "desktop/src": {".css", ".ts", ".tsx"},
    "launcher/Cedar.Launcher": {".cs"},
    "launcher/Cedar.Desktop": {".cs", ".config", ".manifest"},
    "launcher/Cedar.Setup": {".cs"},
}
SCRIPTS = {
    "backup-qdrant-index.ps1",
    "bootstrap.ps1",
    "build-shortcut-icon.ps1",
    "build-windows-launcher.ps1",
    "build-windows-desktop.ps1",
    "build-windows-desktop-installer.ps1",
    "check_deepseek.py",
    "check_tavily.py",
    "create_admin.py",
    "create_user.py",
    "download-qdrant.ps1",
    "desktop_server.py",
    "install-windows-launcher.ps1",
    "native-runtime.ps1",
    "package_workbench.py",
    "package_windows_desktop.py",
    "preflight.py",
    "reindex.py",
    "smoke_workbench.py",
    "start.ps1",
    "stop.ps1",
    "workbench_archive.py",
}
REQUIRED = (
    TOP_LEVEL
    | {f"scripts/{name}" for name in SCRIPTS}
    | {
        "alembic/env.py",
        "app/main.py",
        "desktop/src/App.tsx",
        "desktop/src/components/PaperReport.tsx",
        "launcher/Cedar.Desktop/Program.cs",
        "launcher/Cedar.Desktop/App.config",
        "launcher/Cedar.Desktop/app.manifest",
        "launcher/Cedar.Setup/Program.cs",
        "launcher/Cedar.Setup/SetupEngine.cs",
        "launcher/Cedar.Launcher/LauncherOptions.cs",
        "launcher/Cedar.Launcher/ProcessRunner.cs",
        "launcher/Cedar.Launcher/ProjectLayout.cs",
        "launcher/Cedar.Launcher/SessionLog.cs",
        "launcher/Cedar.Launcher/ShutdownCoordinator.cs",
        "launcher/Cedar.Launcher/StartupCoordinator.cs",
    }
)
LOCK_FILES = {
    ".cedar-verification-readonly": b"readonly\n",
}
MANIFEST = "release-manifest.json"


def allowed(name: str) -> bool:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
        return False
    if name in TOP_LEVEL or (path.parent.as_posix() == "scripts" and path.name in SCRIPTS):
        return True
    return not any(
        part.startswith(".") or part in {"node_modules", "__pycache__"} for part in path.parts
    ) and any(
        name.startswith(directory + "/") and path.suffix in suffixes
        for directory, suffixes in DIRECTORIES.items()
    )


def release_file(root: Path, name: str) -> Path:
    """Never collect files through directory junctions or links, including links inside the tree."""
    path = root
    for part in PurePosixPath(name).parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Unexpected link in release input: {name}")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Release input is outside the source tree: {name}")
    return path


def source_files(root: Path) -> dict[str, bytes]:
    # Source ZIPs do not contain a .git directory. Limit discovery to reviewed folders.
    names = TOP_LEVEL | {f"scripts/{name}" for name in SCRIPTS}
    for folder in DIRECTORIES:
        for directory, subdirs, filenames in os.walk(release_file(root, folder)):
            subdirs[:] = sorted(
                name for name in subdirs
                if name not in {"__pycache__", "node_modules"} and not name.startswith(".")
                and not (Path(directory) / name).is_junction()
            )
            names.update(
                (Path(directory) / name).relative_to(root).as_posix() for name in filenames
            )
    files = {}
    for name in sorted(names):
        if not allowed(name):
            continue
        path = release_file(root, name)
        if not path.is_file():
            continue
        files[name] = path.read_bytes()
    missing = REQUIRED - files.keys()
    if missing:
        raise ValueError(f"Missing release files: {', '.join(sorted(missing))}")
    return files


def _digest(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def _check_env_template(template: bytes) -> None:
    for line in template.decode("utf-8-sig").splitlines():
        key, _, value = line.strip().removeprefix("export ").partition("=")
        key = key.strip().upper()
        if (
            key.isidentifier()
            and key.endswith(("_API_KEY", "_PASSWORD", "_TOKEN", "_PEPPER", "_SECRET"))
            and value.strip() not in {"", '""', "''"}
        ):
            raise ValueError(f"Keep credential field {key} blank in the release template.")


def verify(archive: Path) -> dict:
    with ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read(MANIFEST))
        names = bundle.namelist()
        checksums = manifest["sha256"]
        readonly = manifest["edition"] == "readonly"
        if (
            manifest["edition"] not in {"source", "readonly"}
            or len(names) != len(set(names))
            or set(names) != set(checksums) | {MANIFEST}
            or bool(REQUIRED - checksums.keys())
            or (checksums.keys() & LOCK_FILES.keys()) != (LOCK_FILES.keys() if readonly else set())
        ):
            raise ValueError("Release manifest does not match the archive contents.")
        for name, checksum in checksums.items():
            if not allowed(name) and name not in LOCK_FILES:
                raise ValueError(f"Unexpected release entry: {name}")
            data = bundle.read(name)
            if _digest(data) != checksum or name in LOCK_FILES and data != LOCK_FILES[name]:
                raise ValueError(f"Release file verification failed: {name}")
            if name == ".env.example":
                _check_env_template(data)
            if name == "scripts/start.ps1" and b".cedar-verification-readonly" not in data:
                raise ValueError("Windows launch script is missing the read-only release marker.")
        return manifest


def write_package(destination: Path, files: dict[str, bytes], version: str, edition: str) -> None:
    manifest = {
        "version": version,
        "edition": edition,
        "sha256": {name: _digest(contents) for name, contents in sorted(files.items())},
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        temp_path = Path(staging) / destination.name
        with ZipFile(temp_path, "w") as bundle:
            for name, contents in sorted({**files, MANIFEST: manifest_bytes}.items()):
                info = ZipInfo(name)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                bundle.writestr(info, contents, compress_type=ZIP_DEFLATED, compresslevel=9)
        verify(temp_path)
        os.replace(temp_path, destination)


def build(output: Path) -> list[Path]:
    files = source_files(ROOT)
    _check_env_template(files[".env.example"])
    version = tomllib.loads(files["pyproject.toml"].decode("utf-8"))["project"]["version"]
    output.mkdir(parents=True, exist_ok=True)
    artifacts = []
    for edition, contents in (("source", files), ("readonly", {**files, **LOCK_FILES})):
        destination = output / f"cedar-workbench-{version}-{edition}.zip"
        write_package(destination, contents, version, edition)
        artifacts.append(destination)
    return artifacts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--verify", type=Path, nargs="+", metavar="ZIP")
    args = parser.parse_args()
    if args.verify:
        for archive in args.verify:
            manifest = verify(archive)
            print(f"{archive}: {manifest['edition']} {manifest['version']} verified")
    else:
        for archive in build(args.output.resolve()):
            with archive.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            print(f"{digest}  {archive}")


if __name__ == "__main__":
    main()
