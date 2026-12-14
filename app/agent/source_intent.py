"""Explicit source boundaries shared by both research executors."""

from __future__ import annotations

import re

_NO_WEB = re.compile(
    r"不要(?:联网|使用网络|搜索网页|搜索网络)|禁止(?:联网|搜索网页)|"
    r"不(?:要|得|允许)?联网|"
    r"\b(?:no\s+(?:web|internet|online|external)\s+(?:search|sources?)|"
    r"do\s+not\s+(?:browse|(?:search|use)\s+the\s+web)|without\s+browsing)\b",
    re.I,
)
_SPECIFIC_LOCAL_ONLY = re.compile(
    r"(?<!不)(?<!不要)(?<!不必)(?:只|仅)(?:限于|限|能|可)?"
    r"(?:使用|根据|依据|引用|看|查|用)?(?:我(?:的|上传的)|所选|选中的|"
    r"上传(?:的)?|本地|知识库|附件)|"
    r"\b(?:(?:use\s+only|only\s+(?:use|cite)|based\s+only\s+on|only)\s+"
    r"(?:the\s+)?(?:uploaded|selected|local|attached)\b|"
    r"(?:uploaded|selected|local|attached)\s+(?:sources?|materials?|documents?|files?)\s+only\b)",
    re.I,
)
_UNQUALIFIED_DOCUMENT_ONLY = re.compile(
    r"(?<!不)(?<!不要)(?<!不必)(?:只|仅)(?:限于|限|能|可)?"
    r"(?:使用|根据|依据|引用|看|查|用)?(?:这[些份个篇]|该)?"
    r"(?:文档|文件|原文|资料|材料)|"
    r"\b(?:use\s+only|only\s+(?:use|cite)|based\s+only\s+on)\s+"
    r"(?:the\s+)?(?:documents?|files?|attachments?)\b",
    re.I,
)
_PUBLIC_REFERENCE = re.compile(
    r"公开(?:研究|论文|资料|来源|信息|文献|网页)|"
    r"(?:网络|在线|网上|联网)(?:检索|搜索|资料|来源|论文|研究|信息)|"
    r"\b(?:public|online|web|internet)\s+"
    r"(?:research|papers?|sources?|information|materials?|search)\b",
    re.I,
)


def public_sources_requested(question: str) -> bool:
    return bool(re.search(r"https?://\S+", question, re.I) or _PUBLIC_REFERENCE.search(question))


def local_sources_only(question: str) -> bool:
    """Recognize an explicit local-only or no-web constraint."""
    if _NO_WEB.search(question) or _SPECIFIC_LOCAL_ONLY.search(question):
        return True
    # "Only the original text" can refer to a linked or explicitly public source.
    return not public_sources_requested(question) and bool(
        _UNQUALIFIED_DOCUMENT_ONLY.search(question)
    )
