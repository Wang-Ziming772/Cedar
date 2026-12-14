"""Exercise the installed application over HTTP using a disposable, explicitly named account."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from uuid import uuid4

import httpx


def exercise(base_url: str, output: Path, *, cloud: bool = False) -> None:
    password = os.environ["CEDAR_SMOKE_PASSWORD"]
    output.mkdir(parents=True, exist_ok=False)
    client = httpx.Client(base_url=base_url.rstrip("/") + "/api/v1/", timeout=30)

    def request(method, route, **options):
        response = client.request(method, route, **options)
        if response.is_error:
            raise RuntimeError(
                f"{method} {route} HTTP {response.status_code}: {response.text[:450]}"
            )
        return response

    def wait(route, predicate, seconds=480):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            payload = request("GET", route).json()
            if predicate(payload):
                return payload
            time.sleep(1)
        raise TimeoutError(route)

    try:
        request("POST", "auth/login", json={"username": "workbench-smoke", "password": password})
        client.headers["X-CSRF-Token"] = client.cookies["folio_csrf"]
        slug = "smoke-" + uuid4().hex[:12]
        partition = request("POST", "partitions", json={"name": slug, "slug": slug}).json()["id"]
        prefix = f"partitions/{partition}/"
        kb = request("POST", prefix + "knowledge-bases", json={"name": "公开核验材料"}).json()["id"]
        sample_dir = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "workbench"
        stats = []
        for example in ("sqlite3", "manual"):
            docs = []
            for role in ("old", "new"):
                sample = sample_dir / f"{example}-{role}.md"
                result = request(
                    "POST",
                    prefix + f"knowledge-bases/{kb}/documents",
                    files={
                        "file": (sample.name, sample.read_bytes(), "text/markdown"),
                    },
                ).json()
                docs.append(result["id"])
            versions = wait(
                prefix + "source-versions",
                lambda items, selected=tuple(docs): all(
                    any(
                        s["id"] == vid and s["status"] == "ready" and s["active_build_id"]
                        for s in items
                    )
                    for vid in selected
                ),
            )
            assert all(any(s["id"] == vid for s in versions) for vid in docs)
            key = str(uuid4())
            use_model = example == "sqlite3" and cloud
            body = {
                "client_request_id": key,
                "old_source_version_id": docs[0],
                "new_source_version_id": docs[1],
                "goal": (
                    "从 3.11 升级到 3.12 后 sqlite3 默认事务行为改变了吗？"
                    "哪些接口是新增，另一个默认值在哪一版生效？列迁移动作。"
                    if example == "sqlite3"
                    else "逐项核对端口、等待时间及新增字段。"
                ),
                "allow_cloud": use_model,
                "web_policy": {
                    "official_urls": [
                        "https://docs.python.org/3.12/whatsnew/3.12.html",
                    ]
                    if use_model
                    else []
                },
            }
            start = time.monotonic()
            run = request("POST", prefix + "verification-runs", json=body).json()
            again = request("POST", prefix + "verification-runs", json=body).json()
            assert run["id"] == again["id"]
            run_url = prefix + "verification-runs/" + run["id"]
            result = wait(run_url, lambda r: r["status"] in ("completed", "failed", "cancelled"))
            if result["status"] != "completed":
                raise RuntimeError(f"Research failed: {result['error_code']}")
            elapsed = time.monotonic() - start
            ref = result["artifact"]
            art_url = prefix + f"artifacts/{ref['id']}/revisions"
            report = request("GET", art_url + "/1").json()
            if not report["rows"]:
                raise RuntimeError("Missing findings")
            for row in report["rows"]:
                for citation in row["evidence"]:
                    response = request("GET", prefix + "evidence/" + citation["span_id"]).json()
                    assert citation["excerpt"] in response["text"]
            first = report["rows"][0]["id"]
            edited = request(
                "POST",
                art_url,
                json={"base_revision": 1, "rows": [{"id": first, "notes": "已打开原文"}]},
            ).json()
            assert edited["revision"] == 2 and edited["rows"][0]["notes"] == "已打开原文"
            for fmt in ("md", "csv"):
                response = request("GET", art_url + "/2/export", params={"format": fmt})
                (output / f"{example}.{fmt}").write_bytes(response.content)
            events = request("GET", run_url + "/events").text
            assert "completed" in events
            (output / f"{example}.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            stats.append(
                {
                    "case": example,
                    "run_id": run["id"],
                    "artifact_id": ref["id"],
                    "partition_id": partition,
                    "quality": result["quality"],
                    "seconds": round(elapsed, 2),
                    "rows": len(report["rows"]),
                    "budget": result["budget"]["used"],
                }
            )
            (output / "results.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
            print(
                f"{example}: {len(report['rows'])} rows, {result['quality']}, {elapsed:.1f}s",
                flush=True,
            )
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("output", type=Path)
    parser.add_argument("--cloud", action="store_true")
    args = parser.parse_args()
    exercise(args.base_url, args.output, cloud=args.cloud)
