"""Release metadata must agree for the API, desktop, and distribution packages."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path


def test_workbench_release_metadata_agrees() -> None:
    root = Path(__file__).resolve().parents[2]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    main_source = (root / "app" / "main.py").read_text(encoding="utf-8")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")

    api_version = re.search(r'version="([^"]+)"', main_source)

    assert pyproject["project"]["version"] == "2.0.0rc2"
    assert api_version is not None
    assert api_version.group(1) == pyproject["project"]["version"]
    assert "## [2.0.0rc2]" in changelog
    assert "background_jobs" in changelog
    release = pyproject["project"]["version"].replace("rc", "-rc.")
    desktop = root / "desktop"
    for path in ("package.json", "package-lock.json"):
        data = json.loads((desktop / path).read_bytes())
        assert data["version"] == release
        if "packages" in data:
            assert data["packages"][""]["version"] == release
    assembly = (root / "launcher/ReleaseVersion.cs").read_text(encoding="utf-8")
    build = release.replace("-rc.", ".")
    assert f'AssemblyInformationalVersion("{release}")' in assembly
    assert f'AssemblyFileVersion("{build}")' in assembly
    manifest = (root / "launcher/Cedar.Desktop/app.manifest").read_text(encoding="utf-8")
    assert f'assemblyIdentity version="{build}"' in manifest
    for name in ("desktop", "desktop-installer", "launcher"):
        script = (root / f"scripts/build-windows-{name}.ps1").read_text(encoding="utf-8")
        assert "ReleaseVersion.cs" in script


def test_release_documents_describe_unified_deepseek_flash_model() -> None:
    root = Path(__file__).resolve().parents[2]
    documents = [
        root / "README.md",
        root / "CONFIGURATION.md",
    ]

    for document in documents:
        content = document.read_text(encoding="utf-8")
        assert "deepseek-flash" in content, document.name
        assert "deepseek-v4-flash" not in content, document.name
        assert "deepseek-v4-pro" not in content, document.name


def test_release_documents_describe_windows_launcher() -> None:
    root = Path(__file__).resolve().parents[2]
    documents = [
        root / "README.md",
        root / "CONFIGURATION.md",
        root / "CHANGELOG.md",
    ]

    for document in documents:
        content = document.read_text(encoding="utf-8")
        assert "Cedar.exe" in content, document.name
        assert "install-windows-launcher.ps1" in content, document.name
        assert "Cedar.lnk" in content, document.name
        assert "frontend-v2/" not in content, document.name
