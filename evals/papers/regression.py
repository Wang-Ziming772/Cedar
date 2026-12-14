"""Run routing and frozen-source checks independently of model scores."""

import asyncio
import json
import os
from pathlib import Path

from evals.papers.corpus import DEFAULT_CACHE, check
from evals.run_local import run_evals
from evals.workbench import load_cases, validation


async def main() -> None:
    folder = Path(os.environ["CEDAR_EVAL_DIR"]).resolve()
    route = await run_evals(Path(__file__).parents[1] / "cases.jsonl", folder / "routing.json")
    result = {
        "routing": {k: route[k] for k in ("passed", "failed", "total")},
        "technical_fixtures": validation(load_cases()),
        "paper_fixtures": check(DEFAULT_CACHE),
    }
    payload = json.dumps(result, indent=2, ensure_ascii=False)
    (folder / "static.json").write_text(payload + "\n", encoding="utf-8")
    print(payload)
    if route["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
