"""Evidence selection and deterministic document comparisons over frozen source spans."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from app.verification.signatures import parameter_signature_evidence


@dataclass(frozen=True)
class Passage:
    id: str
    role: str
    version: str
    text: str
    section: str
    ordinal: int
    locator: dict

    def citation(self, excerpt: str) -> dict:
        loc = self.locator
        location = self.section
        page = loc.get("page") or loc.get("page_number")
        if page:
            location = f"第 {page} 页"
        elif loc.get("row") is not None:
            location = f"{location} · 表格行 {loc['row']}"
        return {
            "span_id": self.id,
            "source_version_id": self.version,
            "role": self.role,
            "excerpt": excerpt,
            "location": location or f"第 {self.ordinal + 1} 段",
        }


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def terms(text: str) -> set[str]:
    words = set(re.findall(r"[a-z0-9_.$+-]{2,}", normalize(text)))
    words.update(
        part for word in words.copy() for part in re.split(r"[._-]+", word) if len(part) >= 2
    )
    words.update(
        word[:-1]
        for word in words.copy()
        if len(word) >= 5
        and word.isalpha()
        and word.endswith("s")
        and not word.endswith(("ss", "us", "is"))
    )
    words.difference_update(_STOP_WORDS)
    for sequence in re.findall(r"[\u3400-\u9fff]+", text):
        words.update(sequence[i : i + 2] for i in range(max(1, len(sequence) - 1)))
    return words


_STOP_WORDS = frozenset(
    [
        "the",
        "a",
        "an",
        "in",
        "is",
        "are",
        "of",
        "for",
        "it",
        "from",
        "on",
        "to",
        "or",
        "as",
        "at",
        "adds",
        "add",
        "with",
        "by",
        "also",
        "which",
        "be",
        "this",
        "that",
        "into",
        "no",
        "yes",
        "will",
        "not",
        "then",
        "either",
        "use",
        "used",
        "new",
        "old",
        "documentation",
        "version",
        "source",
        "and",
        "https",
    ]
)


def rank_passages(passages: list[Passage], query: str) -> list[Passage]:
    """Return lexical hits ordered by the rarity of the matching terms and sections."""
    tokens = terms(query)
    matches = [terms(p.section + " " + p.text) & tokens for p in passages]
    frequencies = Counter(term for match in matches for term in match)
    weights = {t: math.log1p(len(passages) / n) for t, n in frequencies.items()}
    scored = [
        (
            math.fsum(weights[t] for t in found)
            + 2 * math.fsum(weights[t] for t in found & terms(p.section)),
            i,
            p,
        )
        for i, (p, found) in enumerate(zip(passages, matches, strict=True))
    ]
    ranked = sorted(scored, key=lambda item: (-item[0], item[1]))
    return [p for score, _, p in ranked if score]


def select_passages(passages: list[Passage], query: str, limit: int) -> list[Passage]:
    """Mix focused results with evenly distributed passages from the selected scope."""
    if limit <= 0:
        return []
    if len(passages) <= limit:
        return passages.copy()
    ranked = rank_passages(passages, query)
    focus_limit = max(1, limit // 2)
    picked = []
    wanted = terms(query)
    for passage in ranked:
        found = terms(passage.section + " " + passage.text) & wanted
        if found:
            picked.append(passage)
            wanted.difference_update(found)
        if not wanted or len(picked) == focus_limit:
            break
    chosen = {p.id for p in picked}
    for passage in ranked:
        if len(picked) >= focus_limit:
            break
        if passage.id not in chosen:
            picked.append(passage)
            chosen.add(passage.id)
    gaps = [p for p in passages if p.id not in chosen]
    count = min(len(gaps), limit - len(picked))
    if count:
        picked.extend(gaps[i * len(gaps) // count] for i in range(count))
    return picked


def row_id(subject: str, index: int = 0) -> str:
    subject = unicodedata.normalize("NFC", subject.strip())
    return "r-" + hashlib.sha256(f"{subject}|{index}".encode()).hexdigest()[:16]


_DEFAULT_SENTENCE = re.compile(
    r"(?P<prefix>(?:(?:the )?default (?P<en>[\w. -]{1,72}) is |"
    r"(?P<direct>[\w. -]{1,72}) defaults to |"
    r"(?P<zh>[\w. -]{1,72}?)(?:的)?默认(?:值)?(?:为|是)\s*))"
    r"(?:(?P<number>[-+]?\d+(?:\.\d+)?)"
    r"(?:\s*(?P<unit>ms|s|min|h|milliseconds?|seconds?|minutes?|hours?|"
    r"毫秒|秒|分钟|小时|%|[KMGT]?i?B))?|(?P<flag>true|false|yes|no|on|off|开启|关闭))"
    r"[.。]?",
    re.I,
)
_PROSE_SCOPE = re.compile(
    r"\b(?:if|unless|when|for|in|under|with|without|only|not|except|may|can|will|"
    r"could|should|during|since|before|after|until|from|as|currently|previously|"
    r"and|or|either|per|at|on|v?\d+)\b|"
    r"如果|若|仅|当|例外|将|预计|以前|以后|可能|才|除外|不|适用|条件|版本|计划|启用时|关闭时",
    re.I,
)


def _default_declaration(p: Passage) -> tuple[str, str, str] | None:
    """Match a complete, unqualified default statement without inferring behavior."""
    text = p.text.strip()
    if len(text) > 160 or "\n" in text:
        return None
    match = _DEFAULT_SENTENCE.fullmatch(text)
    if not match:
        return None
    field = (match["en"] or match["direct"] or match["zh"]).strip()
    if not field or not field[0].isalpha() or _PROSE_SCOPE.search(field):
        return None
    label = f"{field}默认值" if match["zh"] else f"Default {field}"
    unit = "flag" if match["flag"] else match["unit"] or "number"
    return label, match["prefix"].strip(), unit


def _field_key(p: Passage) -> tuple[str, str]:
    if declaration := _default_declaration(p):
        return p.section.strip(), declaration[0]
    # Field separators cover option tables, simple key/value manuals and signatures.
    lead = re.split(r"\s*[：:=（(\t|]\s*|\s+[—–]\s+", p.text.strip(), maxsplit=1)[0]
    key = lead.strip(" `*#-") if lead != p.text.strip() and len(lead) <= 100 else ""
    return p.section.strip(), key


def _single_scalar(p: Passage) -> bool:
    """Pair a literal setting only when its value has no prose scope or qualifications."""
    _, separator, value = (
        re.split(r"([：:=])", p.text.strip(), maxsplit=1)
        if re.search(r"[：:=]", p.text)
        else ("", "", "")
    )
    return bool(
        separator
        and re.fullmatch(
            r"(?:[-+]?\d+(?:\.\d+)?(?:\s*(?:ms|s|min|h|秒|分钟|小时|%|[KMGT]?i?[Bb]))?"
            r"|true|false|yes|no|on|off|null|auto)",
            value.strip(),
        )
    )


def _paired_literals(left: Passage, right: Passage) -> bool:
    before, after = _default_declaration(left), _default_declaration(right)
    if before or after:
        # The exact wording, field and unit must all match. Only the scalar may vary.
        return before == after
    return _single_scalar(left) and _single_scalar(right)


def compare_literals(old: list[Passage], new: list[Passage]) -> list[dict]:
    """Pair exact structure before showing one-sided changes as open questions."""
    matches = SequenceMatcher(
        None,
        [(p.section, p.text.strip()) for p in old],
        [(p.section, p.text.strip()) for p in new],
        autojunk=max(len(old), len(new)) > 500,
    )
    rows: list[dict] = []
    occurrences: Counter[str] = Counter()
    counts = [Counter(_field_key(p) for p in side) for side in (old, new)]

    def append(left: Passage | None, right: Passage | None) -> None:
        p = right or left
        assert p is not None
        section, field = _field_key(p)
        label = field or p.section or p.text.splitlines()[0][:64]
        key = unicodedata.normalize("NFC", (section + "|" + label).strip())
        rid = row_id(key, occurrences[key])
        occurrences[key] += 1
        verified = bool(
            left
            and right
            and _paired_literals(left, right)
            and all(c[_field_key(p)] == 1 for c in counts)
        )
        rows.append(
            {
                "id": rid,
                "change": label,
                "old_value": left.text[:650] if left else "",
                "new_value": right.text[:650] if right else "",
                "conditions": p.section,
                "status": "supported" if verified else "unverified",
                "notes": "",
                "impact": "同一字段的原文有变化。"
                if verified
                else "适用范围或字段对应关系仍待核实。",
                "recommendation": "",
                "evidence": [x.citation(x.text[:650]) for x in (left, right) if x],
                "assertions": [],
                "basis": "literal",
            }
        )

    for tag, i, j, a, b in matches.get_opcodes():
        if tag == "equal":
            continue
        before, after = old[i:j], new[a:b]
        keys: dict[tuple, list[Passage]] = defaultdict(list)
        for p in before:
            keys[_field_key(p)].append(p)
        new_keys = Counter(_field_key(p) for p in after)
        for p in after:
            key = _field_key(p)
            left = keys[key].pop() if key[1] and len(keys[key]) == new_keys[key] == 1 else None
            append(left, p)
        for remaining in keys.values():
            for p in remaining:
                append(p, None)
    return rows


def exact_excerpt(proposed: str, text: str, limit: int = 700) -> str | None:
    """Recover a unique quote across whitespace-only PDF/Markdown line wraps.

    Always store the original slice. A missing word, sign, Markdown delimiter or
    negation is not a line wrap. Never broaden a quote to cover intervening text.
    """
    if len(proposed) < 3 or len(proposed) > limit:
        return None
    if proposed in text:
        return proposed
    words = proposed.split()
    if len(words) < 2:
        return None
    pattern = re.compile(r"\s+".join(re.escape(w) for w in words))
    matches = pattern.finditer(text)
    first = next(matches, None)
    if not first or next(matches, None) or len(first[0]) > limit:
        return None
    return first[0]


def checked_rows(
    raw: object,
    available: dict[str, Passage],
    *,
    old: list[Passage] | None = None,
    new: list[Passage] | None = None,
    goal: str = "",
) -> list[dict[str, Any]]:
    """Only publish references whose short quotation occurs in the selected version."""
    rows: list[dict] = []
    seen: Counter[str] = Counter()
    signature_passages: dict[str, Passage] = {}
    if not isinstance(raw, list):
        return rows
    for candidate in raw[:80]:
        if not isinstance(candidate, dict):
            continue
        title = candidate.get("change")
        if not isinstance(title, str) or not title.strip():
            continue
        row = {
            k: str(candidate.get(k) or "")[:1600]
            for k in (
                "change",
                "conditions",
                "old_value",
                "new_value",
                "impact",
                "recommendation",
            )
        }
        refs = []
        for choice in (
            candidate.get("evidence", []) if isinstance(candidate.get("evidence"), list) else []
        ):
            if not isinstance(choice, dict):
                continue
            p = available.get(str(choice.get("id", "")))
            quote = str(choice.get("quote") or "").strip()
            if p and (exact := exact_excerpt(quote, p.text)):
                refs.append(p.citation(exact))
        identity = unicodedata.normalize("NFC", str(candidate.get("subject") or title).strip())
        if old and new:
            for passage, quote in parameter_signature_evidence(
                identity, title, refs, available, old, new
            ):
                refs = [
                    ref
                    for ref in refs
                    if ref["span_id"] != passage.id or ref["excerpt"] not in quote
                ]
                refs.append(passage.citation(quote))
                signature_passages[passage.id] = passage
        roles = {r["role"] for r in refs}
        status = str(candidate.get("status", "unverified"))
        kind = str(candidate.get("kind", "comparison"))
        if kind not in {"comparison", "effective", "version_fact"}:
            kind = "comparison"
        enough = (
            {"old", "new"} <= roles if kind == "comparison" else bool(roles & {"new", "official"})
        )
        if kind == "effective":
            enough = "official" in roles
        premise = candidate.get("refuted_premise")
        has_premise = (
            status == "conflict"
            and isinstance(premise, str)
            and 4 <= len(premise) <= 600
            and premise in goal
        )
        if status == "conflict":
            enough = len({r["span_id"] for r in refs}) >= 2
            if premise:
                # A user premise is the disputed claim. The independent audit must
                # point to a decisive source excerpt before this row can be published.
                enough = False
        if status not in {"conflict", "supported"} or not enough:
            status = "unverified"
        rows.append(
            {
                **row,
                "id": row_id(identity, seen[identity]),
                "subject": identity,
                "kind": kind,
                "notes": "",
                "status": status,
                "proposed_supported": candidate.get("status") == "supported",
                **({"proposed_refuted_premise": premise} if has_premise else {}),
                "evidence": refs,
                "basis": "semantic",
                "assertions": [],
            }
        )
        seen[identity] += 1
    # Let the auditor resolve the added citations without widening this draft's reference pool.
    available.update(signature_passages)
    return rows
