"""Bound negative claims to the excerpts actually read, preserving Markdown and code."""

from __future__ import annotations

import re

from app.verification.facts import frame

_ABSENCE = re.compile(
    r"(?P<zh>(?:这篇|该篇|本篇|原始|这份|这项|该|本)?"
    r"(?:论文|原文|报告|文档|文章|研究|全文|文中|作者|文献|本文|手册)"
    r"(?:中|里|全文|内|所述)?\s*(?:均|也|并|明确|完全|根本|都)?"
    r"(?:未(?:曾|有|予)?|没有|从未|不曾|不)"
    r"(?:明确|直接|单独|具体|给出过)?(?:报告|给出|列出|具体说明|提到|提及|提供|披露|说明|包含|写明|记录))"
    r"|(?P<en>\b(?:(?:the|this|that)\s+)?(?:paper|study|authors?|article|manual|documentation)"
    r"\s+(?:does not|doesn't|do not|don't|did not|didn't|never|fails? to|has not|have not)"
    r"\s+(?:explicitly\s+)?(?:report|provide|mention|include|detail|specify|list|state)(?:s|ed)?\b)",
    re.I,
)
_HEDGE = re.compile(
    r"已读范围|已读部分|所给片段|所给摘录|已获取的片段|当前摘录|所读片段|可见部分|所引片段|已查阅的"
    r"|(?:supplied|retrieved|available|checked|cited) (?:passages|excerpts)|excerpts checked",
    re.I,
)
_SKIP = re.compile(
    r"^\s*(?:>|#{1,6}\s)|(?:如果|假设|例如|比如|假如|是否|若|可能|也许|有待确认)"
    r"|\b(?:if|suppose|example|whether|may|might|perhaps)\b",
    re.I,
)
_CODE = re.compile(r"\x60+[^\x60\n]*\x60+|\$\$[^$\n]*\$\$|\$[^$\n]+\$|https?://\S+")
_SENTENCE = re.compile(r"[^。！？!?；;\n]+?(?:[。！？!?；;]|\.(?=\s|$)|(?=\n|$))")
_NUMBERING = re.compile(r"^\s*(?:[-*>+]+\s*|\d{1,3}[.)、]\s+)?")
_ORDINAL_HEADER = re.compile(r"^\s*\|\s*\**(?:顺序|序号|行号|编号|no\.?|index|#)\**\s*\|", re.I)
_ORDINAL_CELL = re.compile(r"^(\s*\|\s*)\d{1,6}(?=\s*\|)")
_ABSTAIN = re.compile(
    r"(?:(?:在|根据)?(?:已读范围(?:内)?|已读部分|当前材料|现有资料|现有证据|所给资料|提供的资料|"
    r"已提供的资料|所给片段|提供的片段|这些片段|目前的证据|所给摘录|可见部分)(?:中)?[，, ]*)?"
    r"(?:尚?未(?:能)?(?:找到|查到|核实|确认|确定)|无法(?:核实|确认|判断|确定)|没有足够(?:的)?证据|证据不足)"
    r"|(?:the excerpts checked do not show|there is insufficient evidence|"
    r"i (?:could not find|cannot (?:confirm|determine|verify)))\b",
    re.I,
)


def _sentences(text: str):
    fence = ""
    in_numbered_table = False
    previous_end = -1
    for line in re.finditer(r"[^\n]+", text):
        head = line[0].lstrip()[:3]
        if line.start() != previous_end + 1 or not head.startswith("|"):
            in_numbered_table = False
        previous_end = line.end()
        if head in ("\x60\x60\x60", "~~~"):
            if not fence or fence == head:
                fence = "" if fence else head
            continue
        if fence or line[0].lstrip().startswith(("#", ">", r"\[", "$$")):
            continue
        masked = _CODE.sub(lambda m: " " * len(m[0]), line[0])
        if _ORDINAL_HEADER.match(masked):
            in_numbered_table = True
        elif in_numbered_table:
            masked = _ORDINAL_CELL.sub(lambda m: m[1].ljust(len(m[0])), masked)
        for part in _SENTENCE.finditer(masked):
            if part[0].endswith(("？", "?")) or _SKIP.search(part[0]):
                continue
            yield line.start() + part.start(), part[0]


def qualify_absence(answer: str) -> tuple[str, list[dict]]:
    """Word an unsuccessful search as an observation, never as a claim of exhaustive coverage."""
    if not _ABSENCE.search(answer):
        return answer, []
    edits = []
    notes = []
    for offset, sentence in _sentences(answer):
        if _HEDGE.search(sentence):
            continue
        for match in _ABSENCE.finditer(sentence):
            if match["zh"]:
                wording = "已读范围内未找到"
            else:
                wording = "The excerpts checked do not show"
                if sentence[: match.start()].strip():
                    wording = wording.lower()
            edits.append((offset + match.start(), offset + match.end(), wording))
            if len(notes) < 32:
                notes.append(
                    {
                        "claim": sentence.strip()[:400],
                        "reason": "read_scope",
                        "status": "insufficient",
                        "method": "rule",
                        "withdrawn": False,
                        "sources": [],
                        "references": [],
                    }
                )
    for start, end, wording in reversed(edits):
        answer = answer[:start] + wording + answer[end:]
    return answer, notes


def abstention_only(answer: str) -> bool:
    """Accept a short, unambiguous 'unknown' without demanding a fabricated citation."""
    text = answer.strip().strip("。.")
    if not text or len(text) > 160 or re.search(r"[。.!?！？;；\n|:：]", text):
        return False
    if not _ABSTAIN.match(text) or re.search(
        r"但|然而|因此|所以|实际|确定为|却|另[一外]|反之|[，,]\s*(?:[为是]|仍)"
        r"|\b(?:but|however|therefore|instead|actually)\b",
        text,
        re.I,
    ):
        return False
    facts = frame(text)
    return not (facts.values or facts.trend or facts.future or facts.universal)


def uncited_quantities(answer: str, limit: int) -> list[dict]:
    """Give explicit numeric assertions without a nearby marker an unchecked status."""
    notes = []
    if limit <= 0:
        return notes
    for offset, sentence in _sentences(answer):
        if _HEDGE.search(sentence) or re.search(r"未找到|无法|未能|不确定|尚缺|尚未核实", sentence):
            continue
        if re.search(r"[\[【]\s*[Ss]\s*\d", sentence) or re.match(
            r"\s*[\[【]\s*[Ss]\s*\d", answer[offset + len(sentence) :][:16]
        ):
            continue
        text = _NUMBERING.sub("", sentence).strip().strip("*。.")
        if not re.search(r"\d", text):
            continue
        facts = frame(text)
        if not facts.values or not (
            facts.metrics
            or facts.fields
            or facts.trend
            or (facts.objects and any(v.dimension != "number" for v in facts.values))
        ):
            continue
        notes.append(
            {
                "claim": text[:400],
                "reason": "uncited_quantity",
                "frame": facts.public(),
                "status": "unchecked",
                "method": "rule",
                "sources": [],
                "references": [],
                "withdrawn": False,
            }
        )
        if len(notes) >= limit:
            break
    return notes
