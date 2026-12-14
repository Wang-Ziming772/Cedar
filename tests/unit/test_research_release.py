"""Offline release contracts. No compiler, access to real credentials, or copies of dependencies."""

import hashlib
import json
from pathlib import Path

import pytest

from evals.papers.verify_release import check_results, file_digest, suite_fingerprint
from scripts import package_windows_desktop as desktop
from scripts import package_workbench as source
from scripts import preflight


def put(root: Path, filename: str, body: str = "") -> None:
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def test_release_receipts_detect_added_changed_or_lost_files(tmp_path):
    file = tmp_path / "results.json"
    file.write_bytes(b"{}")
    hashes = {file.name: file_digest(file)}
    check_results(tmp_path, hashes)
    file.write_bytes(b"[]")
    with pytest.raises(ValueError, match="changed"):
        check_results(tmp_path, hashes)
    missing = {**hashes, "missing.json": "0" * 64}
    with pytest.raises(ValueError, match="file list"):
        check_results(tmp_path, missing)
    (tmp_path / "add.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="file list"):
        check_results(tmp_path, hashes)


def test_suite_identity_ignores_platform_line_endings_only(tmp_path):
    file = tmp_path / "tests/test_suite.py"
    file.parent.mkdir()
    file.write_bytes(b"pass\r\n")
    before = suite_fingerprint(tmp_path)
    assert before["count"] == 1
    file.write_bytes(b"pass\n")
    assert suite_fingerprint(tmp_path) == before
    file.write_bytes(b"assert False\n")
    assert suite_fingerprint(tmp_path) != before


def test_published_receipts_match_manifest():
    from evals.papers.verify_release import verify

    verify(Path(__file__).resolve().parents[2])


def sample(root: Path) -> None:
    for name in desktop.REQUIRED_FILES:
        put(root, name, "release")
    put(root, "desktop/package.json", json.dumps({"version": "2.0.0-rc.2"}))
    put(root, "pyproject.toml", '[project]\nversion = "2.0.0rc2"')
    put(root, ".env.example", (Path(__file__).parents[2] / ".env.example").read_text("utf-8"))
    put(root, "desktop/dist/assets/app.js", "public")
    for name in (
        ".env",
        "scripts/custom.py",
        "scripts/reindex.py.bak",
        "data/private.pdf",
        "app/.env",
        "app/dev.db",
        "app/__pycache__/trace.py",
        "app/log.txt",
        "app/user.json",
        "frontend-v2/index.html",
        "desktop/dist/secrets.env",
        "desktop/dist/assets/source.js.map",
        "desktop/dist/assets/.private.js",
        "config/qdrant/staging.yaml",
    ):
        put(root, name, "private")


def test_runtime_staging_only_copies_supported_files(tmp_path: Path) -> None:
    sample(tmp_path)
    stage = tmp_path / "output"
    metadata = desktop.stage_application(tmp_path, stage)
    assert metadata["version"] == "2.0.0-rc.2"
    assert metadata["api_version"] == "2.0.0rc2"
    assert metadata["defaults"] == {
        "DEEPSEEK_MODEL": "deepseek-flash",
        "EMBEDDING_MODEL": "Qwen/Qwen3-Embedding-0.6B",
        "EMBEDDING_DIMENSION": "1024",
        "RERANKER_MODEL": "Qwen/Qwen3-Reranker-0.6B",
        "EMBEDDING_PROVIDER": "none",
        "RERANKER_PROVIDER": "none",
    }
    outputs = {
        p.relative_to(stage).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in stage.rglob("*")
        if p.is_file()
    }
    assert outputs == metadata["application_sha256"]
    assert set(outputs) == desktop.REQUIRED_FILES | {"desktop/dist/assets/app.js"}
    assert {"scripts/reindex.py", "scripts/desktop_server.py"}.issubset(outputs)
    assert all(source.allowed(name) for name in source.REQUIRED | desktop.RUNTIME_FILES)


@pytest.mark.parametrize("key", (
    "AUTH_TOKEN_PEPPER", "TAVILY_API_KEY", "deepseek_api_key", "EMBEDDING_API_KEY",
    "RERANKER_API_KEY", "INITIAL_ADMIN_PASSWORD",
))
def test_env_template_with_values_is_rejected(tmp_path: Path, key: str) -> None:
    sample(tmp_path)
    put(tmp_path, ".env.example", f"{key}=do-not-bundle\n")
    with pytest.raises(ValueError, match="blank"):
        desktop.stage_application(tmp_path, tmp_path / "output")


def test_release_rejects_versions_that_differ(tmp_path: Path) -> None:
    sample(tmp_path)
    put(tmp_path, "desktop/package.json", '{"version": "2.0.0-rc.1"}')
    with pytest.raises(ValueError, match="versions differ"):
        desktop.stage_application(tmp_path, tmp_path / "output")


def test_source_release_ignores_workspaces_and_local_data() -> None:
    for name in source.REQUIRED:
        assert source.allowed(name), name
    assert source.allowed("desktop/src/components/ChatEvidence.tsx")
    assert source.allowed("launcher/Cedar.Setup/SetupEngine.cs")
    assert source.allowed("evals/papers/results/index.html")
    for name in (
        "desktop/dist/index.html",
        "desktop/node_modules/ts/vendor.js",
        "desktop/src/.private/data.ts",
        "desktop/src/node_modules/x.ts",
        "app/__pycache__/x.py",
        ".env",
        "app/x.db",
        "config/qdrant/snapshot.yaml",
        "evals/results/me.json",
        "evals/papers/results/private.html",
        "evals/papers/results/answers.jsonl",
        "data/models/weights",
        "../app/main.py",
        "app/../../app/x.py",
    ):
        assert not source.allowed(name), name


def test_installed_preflight_uses_profile_and_no_implicit_ollama(
    tmp_path: Path, monkeypatch
) -> None:
    root, profile = tmp_path / "program", tmp_path / "profile"
    put(root, "runtime/python/python.exe")
    put(root, "tools/qdrant/qdrant.exe")
    put(
        profile,
        ".env",
        "AUTH_TOKEN_PEPPER=" + "x" * 32 + "\nDEEPSEEK_API_KEY=sample\nWEB_SEARCH_ENABLED=false\n",
    )
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:16821")
    monkeypatch.setattr(preflight, "_port_in_use", lambda *args: False)
    monkeypatch.setattr(
        preflight.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("network")
    )
    assert preflight.run_preflight(root, profile_root=profile) == 0
    assert preflight.run_preflight(root) == 1
