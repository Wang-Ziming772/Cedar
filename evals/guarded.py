"""Run benchmarks in a fresh directory with network providers explicitly opted in."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

from dotenv import dotenv_values

from scripts.package_workbench import release_file

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "tmp/research-accept"


def fingerprint(root: Path) -> dict:
    """Identify evaluated code and fixtures, excluding user data, secrets and run outputs."""
    groups = {
        "backend": ("app/**/*.py", "alembic/**/*.py", "pyproject.toml", "uv.lock", ".env.example"),
        "evaluation": (
            "evals/*.py",
            "evals/papers/*.py",
            "evals/papers/*.cs",
            "evals/papers/cases.jsonl",
            "evals/papers/manifest.json",
            "evals/papers/extension.json",
            "evals/papers/demo-cells.json",
        ),
        "desktop": (
            "desktop/src/**/*.tsx",
            "desktop/src/**/*.ts",
            "desktop/src/**/*.css",
            "desktop/index.html",
            "desktop/package*.json",
            "desktop/vite.config.ts",
            "launcher/*.cs",
            "launcher/Cedar.*/*.cs",
            "launcher/Cedar.*/app.manifest",
            "scripts/*.ps1",
            "scripts/*.py",
        ),
    }
    result = {}
    for group, patterns in groups.items():
        digest = hashlib.sha256()
        files = sorted(
            {
                p.relative_to(root).as_posix()
                for pattern in patterns
                for p in root.glob(pattern)
                if p.is_file()
            }
        )
        for name in files:
            data = (root / name).read_bytes().replace(b"\r\n", b"\n")
            digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
        result[group] = {"sha256": digest.hexdigest(), "count": len(files)}
    return result


def run_directory(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9-]+-\d+", name):
        raise ValueError("Specify only an existing evaluation directory name")
    path = release_file(RUNS, name)
    if not path.is_dir() or path.resolve().parent != RUNS.resolve():
        raise ValueError("No such isolated run")
    return path.resolve()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--services", action="store_true", help="Use configured retrieval APIs")
    parser.add_argument("--cloud", action="store_true", help="Allow paid DeepSeek calls")
    parser.add_argument("--web", action="store_true", help="Enable the public search case")
    parser.add_argument("--timeout", type=int, default=1200)
    parser.add_argument("name")
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9-]+", args.name) or not args.args or args.timeout <= 0:
        parser.error("Choose a simple run name, a positive timeout and a Python command")
    if args.web and (not args.cloud or args.args[:2] != ["-m", "evals.papers.public"]):
        parser.error("Only use --web with --cloud for the public research benchmark")
    directory = RUNS / f"{args.name}-{time.time_ns()}"
    directory.mkdir(parents=True)
    print(directory, flush=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(
            (
                "EMBEDDING_",
                "RERANKER_",
                "DEEPSEEK_",
                "QDRANT_",
                "TAVILY_",
                "OLLAMA_",
                "INITIAL_ADMIN_",
                "WEB_SEARCH_",
                "AUTH_",
                "CEDAR_",
            )
        )
    }
    env.update(
        CEDAR_ENV_FILE=str(directory / "empty.env"),
        DATA_DIR=str(directory),
        DATABASE_URL=f"sqlite+aiosqlite:///{directory.as_posix()}/sandbox.db",
        CEDAR_EVAL_DIR=str(directory),
        AUTH_TOKEN_PEPPER=secrets.token_hex(32),
        APP_ENV="development",
        QDRANT_URL="http://127.0.0.1:1",
        QDRANT_COLLECTION_PREFIX="isolated",
        DEEPSEEK_API_KEY="offline",
        WEB_SEARCH_ENABLED="false",
        OLLAMA_INTENT_ROUTER_ENABLED="false",
        EMBEDDING_PROVIDER="none",
        RERANKER_PROVIDER="none",
        CUDA_VISIBLE_DEVICES="-1",
        RETRIEVAL_TOP_K="12",
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        PYTHONUTF8="1",
        PYTHONUNBUFFERED="1",
    )
    if args.services or args.cloud:
        values = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}
        if args.services:
            env.update(
                {k: v for k, v in values.items() if k.startswith(("EMBEDDING_", "RERANKER_")) and v}
            )
        if args.cloud:
            if not values.get("DEEPSEEK_API_KEY"):
                parser.error("Provide DEEPSEEK_API_KEY to enable cloud evaluation")
            env["DEEPSEEK_API_KEY"] = str(values["DEEPSEEK_API_KEY"])
        if args.web:
            if not values.get("TAVILY_API_KEY"):
                parser.error("Provide TAVILY_API_KEY to enable web evaluation")
            env.update(
                TAVILY_API_KEY=str(values["TAVILY_API_KEY"]),
                WEB_SEARCH_ENABLED="true",
                WEB_SEARCH_MAX_QUERIES="1",
                WEB_SEARCH_MAX_PAGES="2",
                WEB_SEARCH_MAX_RETRIES="0",
            )
    (directory / "source.json").write_text(json.dumps(fingerprint(ROOT), indent=2))
    start = time.monotonic()
    code = 1
    try:
        proc = subprocess.run([sys.executable, *args.args], cwd=ROOT, env=env, timeout=args.timeout)
        code = proc.returncode
    finally:
        info = {"exit_code": code, "seconds": round(time.monotonic() - start, 2)}
        (directory / "resource.json").write_text(json.dumps(info, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
