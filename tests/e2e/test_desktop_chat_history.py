"""Desktop conversation history, streamed Markdown and reader scroll position."""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Error, Page, Route, async_playwright, expect

DIST = Path(__file__).parents[2] / "desktop" / "dist"
STAMP = "2026-11-25T00:00:00Z"


def conversation(conversation_id: str, title: str) -> dict:
    return {
        "id": conversation_id,
        "title": title,
        "retrieval_mode": "documents",
        "knowledge_base_ids": ["kb"],
        "knowledge_base_names": [],
        "message_count": 1,
        "last_message_preview": None,
        "created_at": STAMP,
        "updated_at": STAMP,
    }


@pytest.fixture
async def desktop_page():
    if not (DIST / "index.html").is_file():
        pytest.skip("Build the desktop bundle with npm run build before running the browser test")

    async def serve(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if path.startswith("/desktop/"):
            relative = path.removeprefix("/desktop/") or "index.html"
            await route.fulfill(path=DIST / relative)
        elif path == "/api/v1/auth/me":
            await route.fulfill(json={
                "user": {"id": "operator", "username": "operator", "is_system_admin": True},
                "partitions": [{"id": "lab", "name": "Lab", "slug": "lab", "role": "owner"}],
                "default_reasoning_effort": "high",
                "web_search_enabled": False,
            })
        elif path.endswith("/conversations"):
            await route.fulfill(json=[conversation("a", "Alpha"), conversation("b", "Beta")])
        elif path.endswith("/knowledge-bases"):
            await route.fulfill(json=[{"id": "kb", "name": "Fixture", "ready_document_count": 1}])
        elif path.startswith("/api/v1/partitions/lab/"):
            await route.fulfill(json=[])
        else:
            await route.fulfill(status=404)

    async with async_playwright() as playwright:
        args = ["--disable-gpu", "--js-flags=--max-old-space-size=160"]
        try:
            browser = await playwright.chromium.launch(args=args)
        except Error:
            try:
                browser = await playwright.chromium.launch(channel="msedge", args=args)
            except Error:
                pytest.skip("Install Playwright Chromium or Microsoft Edge for the browser test")
        try:
            page = await browser.new_page()
            await page.route("**/*", serve)
            yield page
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_delayed_history_cannot_replace_the_current_conversation(desktop_page: Page) -> None:
    page = desktop_page
    alpha_pending = asyncio.Event()
    release_alpha = asyncio.Event()
    alpha_finished = asyncio.Event()

    async def history(route: Route) -> None:
        alpha = urlsplit(route.request.url).path.endswith("/a/messages")
        if alpha:
            alpha_pending.set()
            await release_alpha.wait()
        try:
            await route.fulfill(json=[{
                "id": "a-message" if alpha else "b-message",
                "role": "assistant",
                "content": "Alpha history" if alpha else "Beta history",
                "created_at": STAMP,
            }])
        except Error:
            if not alpha:
                raise
        finally:
            if alpha:
                alpha_finished.set()

    await page.route("**/messages?*", history)
    await page.goto("http://127.0.0.1/desktop/")
    await page.locator(".rail-item-title").get_by_text("Alpha", exact=True).click()
    try:
        await asyncio.wait_for(alpha_pending.wait(), timeout=5)
        await page.locator(".rail-item-title").get_by_text("Beta", exact=True).click()
        await expect(page.get_by_text("Beta history", exact=True)).to_be_visible()
        release_alpha.set()
        await asyncio.wait_for(alpha_finished.wait(), timeout=5)
        await page.evaluate(
            "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        await expect(page.get_by_text("Beta history", exact=True)).to_be_visible()
        await expect(page.get_by_text("Alpha history", exact=True)).to_have_count(0)
    finally:
        release_alpha.set()


@pytest.mark.asyncio
async def test_double_enter_while_creating_starts_one_answer(desktop_page: Page) -> None:
    page = desktop_page
    received = asyncio.Event()
    release = asyncio.Event()
    creates = []
    streams = []

    async def create(route: Route) -> None:
        creates.append(route.request.post_data_json)
        received.set()
        await release.wait()
        await route.fulfill(json=conversation(f"new-{len(creates)}", "first question"))

    async def stream(route: Route) -> None:
        streams.append(route.request.post_data_json)
        await route.fulfill(content_type="text/event-stream", body=(
            'event: run\ndata: {"run_id":"run-1"}\n\n'
            'event: token\ndata: {"text":"one answer"}\n\n'
            'event: done\ndata: {"run_id":"run-1","message_id":"a"}\n\n'
        ))

    await page.route("**/messages/stream", stream)
    await page.goto("http://127.0.0.1/desktop/")
    composer = page.locator(".composer-textarea")
    await expect(composer).to_be_editable()
    await page.route("**/conversations", create)
    try:
        await composer.fill("first question")
        await composer.press("Enter")
        await asyncio.wait_for(received.wait(), timeout=5)
        await expect(page.get_by_role("button", name="发送", exact=True)).to_be_disabled()
        await composer.press("Enter")
        await expect(composer).to_have_value("first question")
        async with page.expect_response("**/messages/stream"):
            release.set()
        await expect(page.locator(".composer-textarea")).to_be_editable()
        assert len(creates) == len(streams) == 1
        assert streams[0]["content"] == "first question"
    finally:
        release.set()


@pytest.mark.asyncio
async def test_incomplete_workspace_does_not_offer_an_empty_public_scope(
    desktop_page: Page,
) -> None:
    page = desktop_page
    attempts = 0
    retry_started = asyncio.Event()
    release = asyncio.Event()

    async def scope(route: Route) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await route.fulfill(status=503, json={"detail": "temporarily unavailable"})
            return
        retry_started.set()
        await release.wait()
        await route.fulfill(json=[{"id": "kb", "name": "Fixture", "ready_document_count": 1}])

    await page.route("**/auth/me", lambda route: route.fulfill(json={
        "user": {"id": "operator", "username": "operator", "is_system_admin": True},
        "partitions": [{"id": "lab", "name": "Lab", "slug": "lab", "role": "owner"}],
        "default_reasoning_effort": "high",
        "web_search_enabled": True,
    }))
    await page.route("**/knowledge-bases?*", scope)
    await page.goto("http://127.0.0.1/desktop/")
    try:
        await page.get_by_role("button", name="重新加载工作区").click(timeout=5000)
        await asyncio.wait_for(retry_started.wait(), timeout=5)
        await expect(page.locator(".composer-textarea")).to_have_count(0)
        await expect(page.get_by_text("公开来源", exact=True)).to_have_count(0)
        release.set()
        await expect(page.locator(".composer-textarea")).to_be_editable()
        await expect(page.locator(".composer-toolbar")).to_contain_text("知识库 (1/1)")
        assert attempts == 2
    finally:
        release.set()


@pytest.mark.asyncio
async def test_failed_and_slow_history_never_widen_a_file_scoped_followup(
    desktop_page: Page,
) -> None:
    page = desktop_page
    attempts = 0
    release = asyncio.Event()
    retry_started = asyncio.Event()
    sent = []

    async def history(route: Route) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await route.fulfill(status=503, json={"detail": "temporarily unavailable"})
            return
        retry_started.set()
        await release.wait()
        await route.fulfill(json=[
            {
                "id": "question", "role": "user", "content": "table 1", "created_at": STAMP,
                "document_ids": ["paper-42"],
            },
            {"id": "last", "role": "assistant", "content": "35.8", "created_at": STAMP},
        ])

    async def stream(route: Route) -> None:
        sent.append(route.request.post_data_json)
        await route.fulfill(status=503, json={"detail": "stop after checking scope"})

    await page.route("**/messages?*", history)
    await page.route("**/messages/stream", stream)
    await page.goto("http://127.0.0.1/desktop/")
    await page.locator(".rail-item-title").get_by_text("Alpha", exact=True).click()
    composer = page.locator(".composer-textarea")
    await composer.fill("which row?")
    retry = page.get_by_role("button", name="重新加载历史")
    submit = page.get_by_role("button", name="发送", exact=True)
    try:
        await expect(retry).to_be_visible()
        await expect(submit).to_be_disabled()
        await composer.press("Enter")
        await retry.click()
        await asyncio.wait_for(retry_started.wait(), timeout=5)
        await expect(submit).to_be_disabled()
        await composer.press("Enter")
        await expect(composer).to_have_value("which row?")
        assert not sent
        release.set()
        await expect(page.locator(".scope-choices")).to_contain_text("paper-")
        await expect(submit).to_be_enabled()
        async with page.expect_request("**/messages/stream") as request:
            await composer.press("Enter")
        body = (await request.value).post_data_json
        assert body["document_ids"] == ["paper-42"]
        assert body["knowledge_base_ids"] == ["kb"]
        assert body["retrieval_mode"] == "documents" and body["content"] == "which row?"
        await expect(composer).to_have_value("")
        assert attempts == 2 and sent == [body]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_stream_remains_responsive_and_respects_reader_scroll(desktop_page: Page) -> None:
    page = desktop_page
    await page.add_init_script(r"""
        const originalFetch = window.fetch;
        window.fetch = (url, options) => {
          if (!String(url).endsWith('/messages/stream')) return originalFetch(url, options);
          const body = new ReadableStream({ start(controller) {
            window.emitFrame = (event, data) => {
              const frame = 'event: ' + event + '\ndata: ' + JSON.stringify(data) + '\n\n';
              controller.enqueue(new TextEncoder().encode(frame));
              if (event === 'done') controller.close();
            };
          }});
          return Promise.resolve(new Response(body, {
            headers: {'Content-Type': 'text/event-stream'}
          }));
        };
    """)
    await page.goto("http://127.0.0.1/desktop/")
    await page.locator(".rail-item-title").get_by_text("Alpha", exact=True).click()
    composer = page.locator(".composer-textarea")
    await composer.fill("stream fixture")
    await composer.press("Enter")
    await page.wait_for_function("typeof window.emitFrame === 'function'")

    async def send(event: str, data: dict) -> None:
        await page.evaluate("([event, data]) => window.emitFrame(event, data)", [event, data])
        await page.evaluate(
            "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )

    async def check_pinned(selector: str) -> None:
        await page.wait_for_function("""s => {
          const el = document.querySelector(s);
          return el && el.scrollTop > 0 && el.scrollHeight - el.clientHeight - el.scrollTop <= 2;
        }""", arg=selector, timeout=4000)

    thoughts = page.locator(".thought-body")
    await send("reasoning", {"text": "一行思考\n" * 80})
    await check_pinned(".thought-body")
    await thoughts.hover()
    await page.mouse.wheel(0, -400)
    thought_jump = page.get_by_role("button", name="回到最新思考")
    await expect(thought_jump).to_be_visible()
    paused = await thoughts.evaluate("el => el.scrollTop")
    await send("reasoning", {"text": "后续思考\n" * 35})
    assert abs(await thoughts.evaluate("el => el.scrollTop") - paused) <= 2
    await thought_jump.click()
    await check_pinned(".thought-body")
    await send("reasoning", {"text": "最新一行\n" * 20})
    await check_pinned(".thought-body")
    await send("reasoning", {"text": r"变量 \(d\)"})
    await expect(thoughts.locator(".katex-html")).to_be_visible()

    # Each of these markers may be delivered before its content.
    await send("token", {"text": "## "})
    await expect(page.locator(".cedar-prose h2")).to_have_count(1)
    await send("token", {"text": "标题\n\n- "})
    await expect(page.get_by_role("heading", name="标题")).to_be_visible()
    await send("token", {"text": "项目\n\n1. "})
    await expect(page.locator(".cedar-prose ul li")).to_have_text("项目")
    await send("token", {"text": "有序项\n\n" + "正文段落\n\n" * 60})
    await expect(page.locator(".cedar-prose ol li")).to_have_text("有序项")
    await check_pinned(".chat-scroll")
    chat = page.locator(".chat-scroll")
    await chat.hover()
    await page.mouse.wheel(0, -140)
    chat_jump = page.get_by_role("button", name="回到底部")
    await expect(chat_jump).to_be_visible()
    paused = await chat.evaluate("el => el.scrollTop")
    await send("token", {"text": "新增一批正文\n\n" * 40})
    assert abs(await chat.evaluate("el => el.scrollTop") - paused) <= 2
    await chat_jump.click()
    await check_pinned(".chat-scroll")
    await expect(chat_jump).to_have_count(0)
    await send("token", {"text": "最后一批\n\n" * 20})
    await check_pinned(".chat-scroll")
    answer = chat.locator(".turn-assistant > .cedar-prose")
    await send("token", {"text": r"复杂度 \(O(L\,d^{2})"})
    await expect(answer.locator(".katex")).to_have_count(0)
    await send("token", {"text": "\\)\n\\[\n" + r"\frac{2\times 64\times d}{L\,d^{2}}"})
    await expect(answer.locator("math msup")).to_have_count(1)
    await send("token", {"text": r"=\frac{128}{L\,d}" + "\n\\"})
    await expect(answer.locator(".katex-display")).to_have_count(0)
    await send("token", {"text": "]"})
    await expect(answer.locator(".katex-display math mfrac")).to_have_count(2)
    await send("token", {"text": "\n\n上限 \\(P^\\"})
    await send("token", {"text": r"*\)"})
    await expect(answer.locator("math msup").last).to_have_text("P∗")
    await send("token", {"text": "\n\n" + "`" * 3 + "math\n" + r"\sqrt{2}"})
    await expect(answer.locator("pre code")).to_have_text(r"\sqrt{2}")
    await send("token", {"text": "\n" + "`" * 3})
    await expect(answer.locator("math msqrt")).to_have_count(1)
    await send("done", {"message_id": "answer"})
    await expect(page.locator(".live-status-bar")).to_have_count(0)


@pytest.mark.asyncio
async def test_saved_math_with_code_currency_and_markdown(desktop_page: Page) -> None:
    page = desktop_page
    content = r"""设隐藏宽度 \(d\)、层数 \(L\)。总参数量按 **\(O(L\,d^{2})\)** 增长。
\[
\frac{2\times 64\times d}{L\,d^{2}}=\frac{128}{L\,d}
\]

价格 $5 和 $10。代码示例 `$x$`。

```tex
\[\frac{1}{2}\]
```

| 公式 | 来源 |
| --- | --- |
| $|x|$ | [S1] |

$$x_1$$

无效公式 \(\unknownCommand{q}\) 之后仍有正文。"""
    content += r"""

### 天花板是 \(P^\*\)，而且是**一次性**的

差额 \(\Delta = P^\* - P_{\text{obs}}\) 是**一次性的资源**。

\[
\frac{\partial P^\*}{\partial U} = 0
\]

\[
\frac{dP^\*}{dt} > 0
\]

**一个 \(\partial P^\*/\partial U = 0\) 的算子**。"""

    async def history(route: Route):
        await route.fulfill(json=[{
            "id": "math", "role": "assistant", "content": content, "created_at": STAMP,
            "citations": [{
                "source_id": "S1", "title": "资料", "source_type": "document", "quote": "引用",
            }],
        }])

    await page.route("**/messages?*", history)
    await page.goto("http://127.0.0.1/desktop/")
    await page.locator(".rail-item-title").get_by_text("Alpha", exact=True).click()
    prose = page.locator(".cedar-prose")
    await expect(prose.locator(".katex")).to_have_count(11)
    await expect(prose.locator("strong math msup")).to_have_count(2)
    await expect(prose.locator(".katex-display math mfrac")).to_have_count(4)
    await expect(prose.locator(".katex-display math msub")).to_have_count(1)
    await expect(prose.locator("td .katex-html")).to_be_visible()
    await expect(prose.locator("td .citation-pill")).to_have_text("S1")
    await expect(prose.get_by_text("价格 $5 和 $10。", exact=False)).to_be_visible()
    await expect(prose.locator("code.inline-code")).to_have_text("$x$")
    await expect(prose.locator("pre code")).to_have_text(r"\[\frac{1}{2}\]")
    await expect(prose.locator(".math-source")).to_have_text(r"\unknownCommand{q}")
    await expect(prose.locator("h3 math msup")).to_have_text("P∗")
    await expect(prose.locator("h3 strong")).to_have_text("一次性")
    await expect(prose.locator("strong math msup").last).to_have_text("P∗")
    await page.evaluate("document.fonts.ready")
    assert await page.evaluate(
        "document.fonts.check('16px KaTeX_Math') && document.fonts.check('16px KaTeX_Main')"
    )


@pytest.mark.asyncio
async def test_math_parses_with_nested_markdown_and_keeps_source_examples(
    desktop_page: Page,
) -> None:
    page = desktop_page
    content = r"""
> 1. **矩阵 \(M\)** 与下方的等式
>
>    \begin{align*}
>    a &= b \\
>    c &= d
>    \end{align*}

| $|x|$ | 等式及来源 |
| --- | --- |
| \( \|A\| \) | **$y_1$** [S1] |

行间公式紧跟在句子里\[x^2\]后面还有文字。

\[
\begin{pmatrix}1 & 0 \\ 0 & 1\end{pmatrix}
\]

未完成的公式
\[

~~~tex
\]
\(x\)
~~~

    \[x+1\]

转义金额 \$20 和 $30。

[点此](javascript:alert%281%29) <img src="/outside-markdown">
"""

    async def history(route: Route):
        await route.fulfill(json=[{
            "id": "nested", "role": "assistant", "content": content, "created_at": STAMP,
            "citations": [{
                "source_id": "S1", "title": "资料", "source_type": "document", "quote": "引用",
            }],
        }])

    await page.route("**/messages?*", history)
    await page.goto("http://127.0.0.1/desktop/")
    await page.locator(".rail-item-title").get_by_text("Alpha", exact=True).click()
    prose = page.locator(".cedar-prose")
    await expect(prose.locator(".katex")).to_have_count(7)
    await expect(prose.locator("blockquote li strong math")).to_have_count(1)
    await expect(prose.locator("blockquote li .katex-display math mtable")).to_have_count(1)
    await expect(prose.locator("th math")).to_have_count(1)
    await expect(prose.locator("td math")).to_have_count(2)
    await expect(prose.locator("td .citation-pill")).to_have_text("S1")
    await expect(prose.locator("p .katex-display math msup")).to_have_count(1)
    await expect(prose.locator(".katex-display math mtable")).to_have_count(2)
    await expect(prose.locator("pre code").first).to_have_text("\\]\n\\(x\\)")
    await expect(prose.locator("pre code").last).to_have_text(r"\[x+1\]")
    await expect(prose.get_by_text("转义金额 $20 和 $30。")).to_be_visible()
    await expect(prose.locator("a, img, .math-source")).to_have_count(0)
