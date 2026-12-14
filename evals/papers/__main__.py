"""Fetch and check public paper fixtures or run the isolated retrieval benchmark."""

import argparse
import asyncio
import json
from pathlib import Path

from evals.papers.corpus import DEFAULT_CACHE, check, fetch


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("fetch", "check", "sparse", "retrieval", "demo"))
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--split", choices=("dev", "holdout", "all", "extension"), default="all")
    parser.add_argument("--indexed", action="store_true", help="Build isolated local demo indices")
    parser.add_argument("--only", help="Comma-separated case IDs for a smoke run")
    args = parser.parse_args()
    if args.indexed and args.command != "demo":
        parser.error("--indexed is for the demo command. Use retrieval for a retrieval benchmark.")
    extension = args.split == "extension"
    if extension and args.command not in {"fetch", "check"}:
        parser.error("The extension belongs to the separate end-to-end evaluation only")
    if args.command == "fetch":
        fetch(args.cache, extension=extension)
    if args.command in {"fetch", "check"}:
        print(json.dumps(check(args.cache, extension=extension), indent=2))
        return
    if args.command == "demo":
        from evals.papers.demo import demo

        asyncio.run(demo(args.cache, indexed=args.indexed))
        return
    from evals.papers.retrieval import run

    asyncio.run(run(args.cache, args.split, full=args.command == "retrieval", only=args.only))


if __name__ == "__main__":
    main()
