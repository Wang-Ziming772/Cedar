"""Validate, freeze, and prepare the public workbench migration evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tomllib
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).parent / "fixtures" / "workbench"
STATUSES = {"supported", "conflict", "unverified"}
ROLES = ("old", "new", "official")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_cases() -> dict:
    return tomllib.loads((ROOT / "cases.toml").read_text(encoding="utf-8-sig"))


def normalize(text: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKC", text).casefold().replace("’", "'").replace("`", "").split()
    )


def _download(task: tuple[str, str, str]) -> tuple[str, dict, bytes]:
    import httpx
    from lxml import html
    from trafilatura import extract

    key, url, family = task
    response = httpx.get(url, follow_redirects=True, timeout=35)
    response.raise_for_status()
    content = extract(response.text, output_format="markdown", include_tables=True)
    if not content:
        raise ValueError(f"Could not isolate source text for {key}: {url}")
    fragment = urlsplit(url).fragment
    if family == "rust":
        # A version-pinned release history includes many earlier versions. Take only this release.
        heading = html.fromstring(response.text).get_element_by_id(fragment)
        section = [f"# {heading.text_content().strip('§ ')}"]
        for node in heading.itersiblings():
            if node.tag == "h1":
                break
            text = node.text_content().strip()
            section.append(f"## {text.strip('§ ')}" if node.tag == "h2" else text)
        content = "\n\n".join(section)
    if key == "sqlite_python-official":
        section = re.search(r"(?mi)^#+\s+sqlite3¶?[ \t]*$", content)
        if section:
            content = content[section.start() :]
            next_heading = re.search(r"(?m)\n#+\s+", content)
            if next_heading:
                content = content[: next_heading.start()]
    if family == "tidb":
        # The site renders some configuration tables in prose extraction only partially.
        tables = html.fromstring(response.text).xpath("//table")
        for table in tables:
            rows = [
                " | ".join(" ".join(cell.text_content().split()) for cell in row)
                for row in table.xpath(".//tr")
            ]
            content += "\n\n" + "\n".join(rows)
    data = (content.strip() + "\n").encode()
    return (
        key,
        {
            "url": url,
            "final_url": str(response.url),
            "retrieved_at": datetime.now(UTC).isoformat(),
            "html_sha256": digest(response.content),
            "sha256": digest(data),
            "file": f"{key}.md",
        },
        data,
    )


def freeze(catalog: dict) -> None:
    """Replace the snapshots only after obtaining every referenced public source."""
    downloads = [
        (f"{family}-{role}", source[role], family)
        for family, source in catalog["families"].items()
        for role in ROLES
        if role in source
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        frozen = list(pool.map(_download, downloads))
    destination = ROOT / "sources"
    destination.mkdir(exist_ok=True)
    manifest = {}
    for key, entry, data in frozen:
        (destination / entry["file"]).write_bytes(data)
        manifest[key] = entry
    (ROOT / "snapshots.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def validation(catalog: dict, *, snapshots: bool = True) -> dict:
    families = catalog["families"]
    cases = catalog["cases"]
    ids = [case["id"] for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate task ID")
    case_counts = Counter(families[case["family"]]["split"] for case in cases)
    if case_counts != {"development": 18, "blind": 12}:
        raise ValueError(f"Unexpected split: {case_counts}")
    if Counter(case["family"] for case in cases) != dict.fromkeys(families, 3):
        raise ValueError("Every document family must have precisely three cases.")
    if sum(bool(case.get("representative")) for case in cases) != 6:
        raise ValueError("Expected six representative cases.")

    texts = {}
    if snapshots:
        manifest = json.loads((ROOT / "snapshots.json").read_text(encoding="utf-8"))
        for family, source in families.items():
            for role in ROLES:
                if role not in source:
                    continue
                key = f"{family}-{role}"
                entry = manifest[key]
                content = (ROOT / "sources" / entry["file"]).read_bytes()
                if digest(content) != entry["sha256"] or source[role] != entry["url"]:
                    raise ValueError(f"Source snapshot fingerprint does not match: {key}")
                texts[key] = normalize(content.decode())
    status_counts: Counter[str] = Counter()
    assertion_counts: Counter[str] = Counter()
    missing = []
    for case in cases:
        family = case["family"]
        for entry in case["gold"]:
            role, anchor, status, claim = entry.split("|", 3)
            if (
                role not in ROLES
                or status not in STATUSES
                or not anchor.strip()
                or not claim.strip()
            ):
                raise ValueError(f"Invalid assertion in {case['id']!r}")
            if not families[family].get(role):
                raise ValueError(f"Missing {role} source in {family}")
            key = f"{family}-{role}"
            if snapshots and normalize(anchor) not in texts[key]:
                missing.append(f"{case['id']} [{key}]: {anchor}")
            assertion_counts[families[family]["split"]] += 1
            status_counts[status] += 1
    if assertion_counts["blind"] < 60:
        raise ValueError("Blind tasks must cover at least 60 factual assertions.")
    if missing:
        raise ValueError("Cannot locate source anchors:\n" + "\n".join(missing))
    return {
        "cases": case_counts,
        "assertions": assertion_counts,
        "statuses": status_counts,
        "checked_snapshots": len(texts),
        "human_scored": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--freeze", action="store_true", help="Fetch the fixed public source set.")
    parser.add_argument(
        "--catalog-only",
        action="store_true",
        help="Validate case definitions without snapshots.",
    )
    args = parser.parse_args()
    catalog = load_cases()
    if args.freeze:
        freeze(catalog)
    print(json.dumps(validation(catalog, snapshots=not args.catalog_only), ensure_ascii=False))


if __name__ == "__main__":
    main()
