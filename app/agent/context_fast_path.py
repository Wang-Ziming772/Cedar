"""Deterministic routing for operations on the preceding assistant result."""

from __future__ import annotations

import re
from typing import Literal

ContextAction = Literal["transform", "translate", "continue", "supplement"]

_CONSENT_RE = re.compile(
    r"^(?:请)?(?:我)?(?:同意|允许|可以|好的|好|继续)(?:你)?"
    r"(?:使用|进行|补充|继续|模型|自身|知识|说明|原问题|这|该|部分|吧|。|！|!|\s)*$",
    re.IGNORECASE,
)
_DIRECT_SUPPLEMENT_RE = re.compile(
    r"^(?:请)?(?:继续)?补充(?:这|该)?(?:部分)?(?:模型|自身)?知识(?:吧)?$|"
    r"^(?:请)?(?:用|使用)(?:模型|自身)?知识(?:进行)?补充(?:吧)?$",
    re.IGNORECASE,
)
_RESEARCH_RE = re.compile(
    r"(?:重新|再次|再)(?:检索|搜索|查询|查找)|(?:联网|上网|网络)(?:检索|搜索|查询|查)|"
    r"(?:最新|实时|当前)(?:资料|信息|消息|进展|数据|价格|状态)?|"
    r"(?:检索|搜索|查询)(?:最新|官方|网络)|"
    r"\b(?:search|browse|look\s+up|latest|current)\b",
    re.IGNORECASE,
)
_NO_RESEARCH_RE = re.compile(
    r"(?:不要|无需|不必)(?:重新|再)?(?:检索|搜索|查询|联网)",
    re.IGNORECASE,
)
_FRESH_FACT_RE = re.compile(
    r"(?:最新|实时|当前)(?:官方|网络|外部|资料|信息|消息|进展|数据|价格|状态)",
    re.IGNORECASE,
)
_DOCUMENT_REFERENCE_RE = re.compile(
    r"《[^》]+》|\b[^\s<>《》]+\.(?:pdf|md|docx?|pptx?|xlsx?|txt)\b",
    re.IGNORECASE,
)
_TRANSLATE_RE = re.compile(
    r"(?:翻译|译成|翻成).*(?:上一|上面|刚才|前面|回答|内容|段)|"
    r"(?:上一|上面|刚才|前面|回答|内容|段).*(?:翻译|译成|翻成)|"
    r"\btranslate\b.*\b(?:above|previous|last|answer|response)\b",
    re.IGNORECASE,
)
_TRANSFORM_RE = re.compile(
    r"(?:上一|上面|刚才|前面|已有|这些|该)(?:的)?(?:回答|内容|结论|结果|信息|文本|段落)?"
    r".*(?:压缩|精简|缩写|改写|润色|整理|转换|改成|变成|列成|做成|总结)|"
    r"(?:不要|无需|不必)(?:重新|再)?(?:检索|搜索|查询).*(?:压缩|精简|改写|整理|转换|表格|要点)|"
    r"(?:压缩|精简|改写|润色|整理|转换|改成|变成|列成|做成)"
    r".*(?:上一|上面|刚才|前面|回答|内容|结论|结果|表格|要点)|"
    r"\b(?:rewrite|reformat|condense|shorten|summarize)\b.*"
    r"\b(?:above|previous|last|answer|response)\b",
    re.IGNORECASE,
)
_CONTINUE_RE = re.compile(
    r"^(?:请)?(?:继续|接着)(?:展开|说明|解释|分析|写|讲|补充|完善|细化)?"
    r"(?:第[一二三四五六七八九十\d]+(?:点|项|部分|节))?[吧。！!\s]*$|"
    r"(?:继续|接着)(?:展开|说明|解释|分析|写|讲|补充|完善|细化)"
    r"(?:上一|上面|刚才|前面|回答|内容|结论|第[一二三四五六七八九十\d]+(?:点|项|部分|节))|"
    r"\b(?:continue|expand|elaborate)\b.*\b(?:above|previous|last|point|answer)\b",
    re.IGNORECASE,
)
_NEW_ANALYTICAL_CLAIM_RE = re.compile(
    r"(?:数据流|信息流|协作关系|交互关系|依赖关系|因果关系|因果机制|工作机制|"
    r"实现机制|实现原理|内部机制|模块之间|组件之间|架构关系|调用链|处理链路|"
    r"如何协同|为什么会|推导过程)|"
    r"\b(?:data\s+flow|information\s+flow|causal\s+(?:relation|mechanism)|"
    r"component\s+(?:interaction|collaboration)|module\s+(?:interaction|dependency)|"
    r"implementation\s+(?:mechanism|details)|internal\s+mechanism|call\s+chain)\b",
    re.IGNORECASE,
)
_NON_TASK_INSERT_RE = re.compile(
    r"^(?:谢谢|多谢|好的|好|明白了?|知道了?|收到|我先看看|先让我看看|"
    r"稍等|等一下|先这样|暂时不用)(?:吧|了|。|！|!|\s)*$",
    re.IGNORECASE,
)
_DECLINE_SUPPLEMENT_RE = re.compile(
    r"(?:不用|不要|无需|不必|取消|停止)(?:再|继续)?补充|(?:先这样|到此为止)",
    re.IGNORECASE,
)


def _normalise_consent_text(text: str) -> str:
    without_no_search = _NO_RESEARCH_RE.sub("", text)
    return re.sub(r"[，,。.!！；;：:\s]+$", "", without_no_search.strip())


def _is_supplement_consent(text: str) -> bool:
    candidate = _normalise_consent_text(text)
    return bool(
        _CONSENT_RE.fullmatch(candidate)
        or _DIRECT_SUPPLEMENT_RE.fullmatch(candidate)
    )


def should_supersede_pending_supplement(message: str) -> bool:
    """Return whether a new user turn replaces an unconsumed supplement request."""
    text = " ".join(message.strip().split())
    if not text or _is_supplement_consent(text):
        return False
    if _DECLINE_SUPPLEMENT_RE.search(text):
        return True
    if _NON_TASK_INSERT_RE.fullmatch(text):
        return False
    research_request = _RESEARCH_RE.search(_NO_RESEARCH_RE.sub("", text))
    if _DOCUMENT_REFERENCE_RE.search(text) or _FRESH_FACT_RE.search(text) or research_request:
        return True
    if _TRANSLATE_RE.search(text) or _TRANSFORM_RE.search(text) or _CONTINUE_RE.search(text):
        return False
    return bool(
        re.search(
            r"[?？]|(?:请|帮我|给我|讲讲|说说|解释|介绍|分析|比较|核验|"
            r"回答|告诉|整理|总结|列出|生成|制作|写一)",
            text,
            re.IGNORECASE,
        )
    )


def classify_context_action(
    message: str,
    *,
    has_prior_answer: bool,
    pending_supplement: bool,
    explicit_continuation: bool,
) -> ContextAction | None:
    """Return a safe context-only action, or ``None`` for the full RAG path."""
    text = " ".join(message.strip().split())
    if not text or not has_prior_answer:
        return None

    # Any request for new evidence must win over every context-only action,
    # including a valid supplement continuation token.  Remove only explicit
    # "do not search" clauses before looking for a remaining positive signal.
    research_request = _RESEARCH_RE.search(_NO_RESEARCH_RE.sub("", text))
    if (
        _DOCUMENT_REFERENCE_RE.search(text)
        or _FRESH_FACT_RE.search(text)
        or research_request
    ):
        return None

    if pending_supplement and (
        explicit_continuation or _is_supplement_consent(text)
    ):
        return "supplement"

    if _TRANSLATE_RE.search(text):
        return "translate"
    if _TRANSFORM_RE.search(text):
        return "transform"
    if _CONTINUE_RE.search(text):
        # A pure continuation may reuse the prior answer.  Requests for new
        # mechanisms, causal links, or module relationships introduce claims
        # that the prior answer may not support, so they must re-enter RAG.
        if _NEW_ANALYTICAL_CLAIM_RE.search(text):
            return None
        return "continue"
    return None
