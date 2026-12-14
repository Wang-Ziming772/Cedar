"""Assemble a standalone Cedar Windows release from the locked Windows environment."""

from __future__ import annotations

import argparse
import collections.abc
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import zipfile
from pathlib import Path

from packaging.requirements import Requirement

if __package__:
    from .package_workbench import _check_env_template, allowed, release_file
    from .preflight import load_env_file
else:
    from package_workbench import _check_env_template, allowed, release_file
    from preflight import load_env_file

RUNTIME_FILES = {
    "alembic.ini",
    ".env.example",
    "config/qdrant/production.yaml",
    "scripts/start.ps1",
    "scripts/stop.ps1",
    "scripts/native-runtime.ps1",
    "scripts/desktop_server.py",
    "scripts/backup-qdrant-index.ps1",
    "scripts/download-qdrant.ps1",
    "scripts/preflight.py",
    "scripts/reindex.py",
}
REQUIRED_FILES = RUNTIME_FILES | {
    "app/main.py",
    "alembic/env.py",
    "desktop/dist/index.html",
}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def application_files(root: Path) -> collections.abc.Iterator[str]:
    """Use the same source policy as the source package plus the production Vite output."""
    yield from sorted(RUNTIME_FILES)
    for folder in ("app", "alembic", "desktop/dist"):
        for current, subdirs, files in os.walk(release_file(root, folder)):
            subdirs[:] = sorted(
                d
                for d in subdirs
                if not d.startswith(".") and d not in {"__pycache__", "node_modules"}
            )
            for child in subdirs:
                release_file(root, (Path(current) / child).relative_to(root).as_posix())
            for filename in sorted(files):
                if filename.startswith("."):
                    continue
                path = Path(current) / filename
                name = path.relative_to(root).as_posix()
                if folder == "desktop/dist":
                    if name == "desktop/dist/index.html" or (
                        name.startswith("desktop/dist/assets/")
                        and path.suffix in {".css", ".js", ".ttf", ".woff", ".woff2", ".svg"}
                    ):
                        yield name
                elif allowed(name):
                    yield name


def stage_application(root: Path, stage: Path) -> dict:
    template = release_file(root, ".env.example")
    _check_env_template(template.read_bytes())
    defaults = load_env_file(template)
    version = tomllib.loads(release_file(root, "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    desktop_version = json.loads(release_file(root, "desktop/package.json").read_bytes())["version"]
    if version.replace("rc", "-rc.") != desktop_version:
        raise ValueError("Desktop and API release versions differ.")
    hashes = {}
    for name in application_files(root):
        source = release_file(root, name)
        output = stage / name
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, output)
        hashes[name] = sha256(output)
    if missing := REQUIRED_FILES.difference(hashes):
        raise ValueError(f"Missing desktop release files: {sorted(missing)}")
    return {
        "version": desktop_version,
        "api_version": version,
        "application_sha256": hashes,
        "defaults": {
            key: defaults[key]
            for key in (
                "DEEPSEEK_MODEL",
                "EMBEDDING_PROVIDER",
                "EMBEDDING_MODEL",
                "EMBEDDING_DIMENSION",
                "RERANKER_MODEL",
                "RERANKER_PROVIDER",
            )
        },
    }


def copy_locked_dependencies(root: Path, destination: Path) -> dict[str, str]:
    requirements = subprocess.check_output(
        [
            "uv",
            "export",
            "--offline",
            "--locked",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--no-annotate",
            "--no-header",
            "--format",
            "requirements.txt",
        ],
        cwd=root,
        encoding="utf-8",
    )
    site_packages = Path(sysconfig.get_path("purelib")).resolve()
    versions = {}
    for line in requirements.splitlines():
        if not line.strip():
            continue
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        distribution = importlib.metadata.distribution(requirement.name)
        if distribution.version not in requirement.specifier:
            raise ValueError(
                f"Installed {requirement.name} {distribution.version}. Expected {requirement}."
            )
        versions[requirement.name] = distribution.version
        for entry in distribution.files or ():
            if (
                ".." in entry.parts
                or entry.suffix in {".pyc", ".pyo"}
                or entry.name in {"direct_url.json", ".env"}
            ):
                continue
            source = Path(distribution.locate_file(entry)).resolve(strict=True)
            if not source.is_relative_to(site_packages):
                raise ValueError(f"Dependency escaped the selected Python environment: {source}")
            output = destination / entry
            if not output.resolve().is_relative_to(destination.resolve()):
                raise ValueError("Invalid dependency path.")
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, output)
    return versions


def stage_release(
    root: Path, stage: Path, binaries: Path, python_zip: Path, bootstrapper: Path
) -> None:
    stage.mkdir(parents=True)
    application = stage_application(root, stage)
    for name in (
        "Cedar.exe",
        "Cedar.exe.config",
        "Microsoft.Web.WebView2.Core.dll",
        "Microsoft.Web.WebView2.WinForms.dll",
        "WebView2Loader.dll",
        "WebView2-LICENSE.txt",
    ):
        shutil.copy2(release_file(binaries, name), stage / name)
        application["application_sha256"][name] = sha256(stage / name)

    qdrant = stage / "tools/qdrant/qdrant.exe"
    qdrant.parent.mkdir(parents=True)
    shutil.copy2(release_file(root, "tools/qdrant/qdrant.exe"), qdrant)
    shutil.copy2(bootstrapper, stage / "MicrosoftEdgeWebview2Setup.exe")

    python_path = stage / "runtime/python"
    with zipfile.ZipFile(python_zip) as runtime:
        runtime.extractall(python_path)
    (python_path / "python312._pth").write_text(
        "python312.zip\n.\nLib\\site-packages\n..\\..\nimport site\n",
        encoding="ascii",
    )
    versions = copy_locked_dependencies(root, python_path / "Lib/site-packages")
    manifest = {
        "name": "Cedar Desktop",
        **application,
        "architecture": "win-x64",
        "python": "3.12.10",
        "python_archive_sha256": sha256(python_zip),
        "qdrant_sha256": sha256(qdrant),
        "webview2_sdk": "1.0.4314.35",
        "webview2_bootstrapper_sha256": sha256(bootstrapper),
        "lock_sha256": sha256(root / "uv.lock"),
        "distributions": versions,
    }
    (stage / "release-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def bundle(stage: Path, stub: Path, output: Path) -> None:
    # Appending with zipfile records offsets from the start of the executable.
    temporary = output.with_suffix(".tmp")
    shutil.copyfile(stub, temporary)
    with zipfile.ZipFile(
        temporary, "a", compression=zipfile.ZIP_DEFLATED, compresslevel=1
    ) as archive:
        archive.writestr("installer-stub-length", str(stub.stat().st_size))
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                archive.write(path, "program/" + path.relative_to(stage).as_posix())
    temporary.replace(output)
    digest = sha256(output)
    output.with_suffix(".sha256").write_text(f"{digest}  {output.name}\n", encoding="utf-8")
    print(f"Built {output} ({output.stat().st_size / 2**30:.2f} GiB)", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--stage", type=Path, help="Keep the full uncompressed program for inspection."
    )
    parser.add_argument("--binaries", type=Path, required=True)
    parser.add_argument("--stub", type=Path, required=True)
    parser.add_argument("--python-zip", type=Path, required=True)
    parser.add_argument("--webview-bootstrapper", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info[:3] != (3, 12, 10) or sys.maxsize < 2**32:
        parser.error("Use the Cedar Windows environment on CPython 3.12.10 x64.")
    # Default builds do not leave a second copy of the Python runtime after packaging.
    with tempfile.TemporaryDirectory(prefix="cedar-release-", dir=args.stub.parent) as scratch:
        stage = args.stage or (Path(scratch) / "program")
        stage_release(args.root, stage, args.binaries, args.python_zip, args.webview_bootstrapper)
        bundle(stage, args.stub, args.output)


if __name__ == "__main__":
    main()
