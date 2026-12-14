"""Smoke test the public result explorer without network access, services or models."""

import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from evals.papers.report import RESULTS, render


def check() -> None:
    folder = Path(os.environ["CEDAR_EVAL_DIR"]).resolve(strict=True)
    assert folder.parent == RESULTS.parents[2] / "tmp" / "research-accept"
    assert os.environ.get("CUDA_VISIBLE_DEVICES") == "-1"
    src = RESULTS / "index.html"
    assert src.read_bytes() == render().encode()
    shells = sorted(
        (Path(os.environ["LOCALAPPDATA"]) / "ms-playwright").glob(
            "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe"
        ),
        reverse=True,
    )
    failures = []
    with sync_playwright() as client:
        browser = client.chromium.launch(
            executable_path=shells[0] if shells else None,
            headless=True,
            args=[
                "--disable-gpu",
                "--disable-gpu-compositing",
                "--disable-background-networking",
                "--renderer-process-limit=1",
                "--disable-extensions",
            ],
        )
        try:
            page = browser.new_page(viewport={"width": 1410, "height": 932}, offline=True)
            page.set_default_timeout(3200)
            page.on("pageerror", lambda exc: failures.append(str(exc)[:180]))
            page.on(
                "request",
                lambda req: (
                    failures.append("external request") if not req.url.startswith("file:") else None
                ),
            )
            page.goto(src.as_uri())

            def capture(name):
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not failures, failures
                page.screenshot(path=folder / (name + ".png"), animations="disabled")

            def tab(name):
                page.locator("nav [data-nav=" + name + "]").click()
                expect(page.locator("[aria-current=page]")).to_have_attribute("data-nav", name)

            expect(page.locator("#cells tr")).to_have_count(37)
            expect(page.locator(".operand b")).to_have_text(["35.8", "35.9"])
            expect(page.locator(".operand a").first).to_have_attribute(
                "href", "https://arxiv.org/pdf/1901.04085v5#page=3"
            )
            capture("comparison")
            expect(page.locator("#controlVerdict")).to_contain_text("与原文冲突")
            for case, result in (
                ("as_printed", "有支持"),
                ("unit", "单位"),
                ("cutoff", "MRR@20"),
                ("blank_zero", "留空"),
                ("ambiguous", "未指定"),
            ):
                page.locator("#controlType").select_option(case)
                expect(page.locator("#controlVerdict")).to_contain_text(result)
            page.locator("#controlRow").select_option("21")
            expect(page.locator("#controlVerdict")).to_contain_text("our training")
            expect(page.locator("#controlVerdict a")).to_have_attribute(
                "href", "https://arxiv.org/pdf/2004.12832v2#page=7"
            )
            page.locator("#controlVerdict").scroll_into_view_if_needed()
            capture("controls")
            for preset, label in (
                ("同列差值", "36.5 − 16.7 = 19.8"),
                ("KNRM 转引", "分歧"),
                ("不同划分", "条件不同"),
                ("计分口径", "不足"),
                ("原表留空", "留空"),
            ):
                page.get_by_role("button", name=preset).click()
                expect(page.locator(".outcome")).to_contain_text(label)
            page.locator("#onlyBlank").check()
            expect(page.locator("#cells tr")).to_have_count(7)
            page.locator("#paper").select_option("colbert")
            expect(page.locator("#cells tr")).to_have_count(2)
            page.locator("#onlyBlank").uncheck()
            page.locator("#model").fill("KNRM")
            page.locator('[data-pick="14"]').click()
            expect(page.locator(".operand b").last).to_have_text("19.8")
            tab("retrieval")
            expect(page.locator("#ranks details")).to_have_count(24)
            capture("retrieval")
            page.locator("#rankTabs [data-key=worse]").click()
            expect(page.locator("#ranks details")).to_have_count(2)
            page.locator("#ranks summary").first.click()
            expect(page.locator("#ranks details[open] a").first).to_be_visible()
            page.locator('#benchTabs [data-key="1"]').click()
            expect(page.locator(".strip")).to_contain_text("57 / 64")
            tab("answers")
            expect(page.locator("details")).to_have_count(12)
            capture("answers")
            for key, size in [
                ("frozen", 12),
                ("replay", 12),
                ("layout", 3),
                ("quotes", 3),
                ("follow", 3),
            ]:
                page.locator(f"#answerTabs [data-key={key}]").click()
                expect(page.locator("details")).to_have_count(size)
                page.locator("summary").first.click()
                expect(page.locator("details[open] .expanded")).to_be_visible()
            page.locator("#answerTabs [data-key=web]").click()
            expect(page.locator("article")).to_have_count(2)
            tab("versions")
            expect(page.locator(".strip")).to_contain_text("13 / 15")
            capture("versions")
            for name in ("papers", "retrieval", "answers", "versions"):
                page.set_viewport_size({"width": 390, "height": 844})
                tab(name)
                capture("narrow-" + name)
            assert not failures, failures
        finally:
            browser.close()
    print("Offline explorer checked, 4 views, 2 widths, filters, pagination anchors, no network.")


if __name__ == "__main__":
    check()
