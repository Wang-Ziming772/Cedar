"""Reject contradictions in version reports even when both model passes agree."""

from __future__ import annotations

import re

from app.verification.facts import check_fragment, frame, normal, values_supported

_SYMBOL = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+|"
    r"[A-Z][a-z]+(?:[A-Z][a-z]+){2,}|[A-Za-z][A-Za-z0-9_]*(?:\.[a-zA-Z_][\w]*)+)"
    r"(?![A-Za-z0-9_])",
    re.ASCII,
)
_PRIOR = re.compile(
    r"此前|以前|原本|曾经|旧版|不再|改为|取代|变更为|前一|之前|以往|"
    r"(?<![a-z])(?:previously|before|prior|used to|no longer|changed from|"
    r"instead of|replaced?|formerly|earlier|as it did|as in|continues? to)(?![a-z])",
    re.I,
)
_INTRO = re.compile(
    r"新增|引入|首次|(?<![a-z])(?:introduc(?:ed|es?)|adds?|added|may now|now supports?)(?![a-z])",
    re.I,
)
_ABSENT = re.compile(
    r"^(?:未(?:提供|支持|引入|出现)|不存在|没有|无|不支持|无此参数|"
    r"not (?:available|supported|present)|"
    r"absent|none|n/a|—|-)$",
    re.I,
)


def _unquoted_identifier(change: str, quotes: list[str]) -> str | None:
    for match in _SYMBOL.finditer(change):
        name = match[0]
        pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])")
        if not any(pattern.search(q) for q in quotes):
            return name
    return None


_GAPS = re.compile(
    r"未(?:提及|列出|说明|找到|确认|核实|能确认)|无法(?:确定|确认|判断)|不详|未知|"
    r"(?<![a-z])(?:unknown|unverified|not (?:found|stated|specified|mentioned))(?![a-z])",
    re.I,
)
_POSITIVE = re.compile(r"^(?:true|yes|on|enabled|开启|启用|是)$", re.I)
_NEGATIVE = re.compile(r"^(?:false|no|off|disabled|关闭|禁用|否)$", re.I)
_VALUES = re.compile(
    r"(?<![a-z])(?:true|false|off|enabled|disabled)(?![a-z])|"
    r"(?<=\W)on(?=\s*(?:[,;.。]|$))|开启|启用|关闭|禁用",
    re.I,
)
_TRANSITION = re.compile(
    r"(?:从|由|\bfrom\s+)([^，,。；;\n]{1,60}?)\s*(?:改为|变为|调整为|降到|升到|增加到|"
    r"变更为|调整到|改成|变成|增至|降至|至|→|\bto\s+)([^，,。；;\n]{1,60})",
    re.I,
)
_CURRENT = re.compile(
    r"当前|目前|已经|已生效|现在|(?<![a-z])(?:currently|now|already)(?![a-z])", re.I
)
_GUARD_REASONS = {
    "different_objects": "对象不匹配",
    "different_versions": "版本不匹配",
    "different_datasets": "数据集不同",
    "different_metrics": "指标不同",
    "different_splits": "数据划分不同",
    "different_field": "参数不同",
    "unit": "单位不匹配",
    "value": "数值不匹配",
    "effective_date": "生效时间或计划状态不符",
    "polarity": "肯定与否定相反",
    "direction": "变化方向相反",
    "overgeneralized": "结论范围超出引文",
}


def _check_side(text: str, quotes: list[str], *, future_qualified: bool) -> str | None:
    clean = normal(text).strip(" \x60。.，,;；")
    if not clean or _GAPS.search(clean) or not quotes:
        return None
    # Do not accidentally verify a number in a different version or in a different field.
    parts = [
        part.strip()
        for quote in quotes
        for part in re.split(r"[；;\n。]|\.(?=\s+[A-Z])", quote)
        if part.strip()
    ]
    if not parts:
        return None
    claim = frame(clean)
    if _POSITIVE.fullmatch(clean) or _NEGATIVE.fullmatch(clean):
        polarities = {
            bool(_POSITIVE.fullmatch(m[0]))
            for proof in parts
            for m in _VALUES.finditer(proof)
            if _POSITIVE.fullmatch(m[0]) or _NEGATIVE.fullmatch(m[0])
        }
        if polarities and bool(_POSITIVE.fullmatch(clean)) not in polarities:
            return "polarity"
    matching = [proof for proof in parts if not claim.values or values_supported(clean, [proof])]
    if claim.values and not matching:
        if len(claim.values) == 1 or not values_supported(clean, parts):
            units = {v.dimension for proof in parts for v in frame(proof).values}
            return (
                "unit" if units and any(v.dimension not in units for v in claim.values) else "value"
            )
        # Multiple separate facts may have different supporting fragments.
        return None
    if (
        claim.values
        and not (claim.future or future_qualified)
        and all(frame(proof).future for proof in matching)
    ):
        return "effective_date"
    decisions = [check_fragment(clean, proof) for proof in matching]
    if decisions and all(d.locked and d.status != "supported" for d in decisions):
        reason = decisions[0].reason
        if reason == "effective_date" and future_qualified and not _CURRENT.search(clean):
            return None
        if reason in _GUARD_REASONS:
            return reason
    return None


_RELEASE = re.compile(r"(?<![\d.])\d+(?:\.\d+){1,3}(?!\d|\.\d)")
_LABEL_IN_PROSE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+){1,3})(?=\s*(?:"
    r"(?:与|和|、|及)\s*v?\d+(?:\.\d+){1,3}\s*(?:中|版本|版中)|"
    r"尚未(?:生效|启用|引入|支持)|中|版中|版本|新增|发布|引入))",
    re.I,
)


def version_gap(row: dict, *, labels: tuple[str, str] | None = None) -> str | None:
    """Veto only. Independent semantic review and original quote matching remain required."""
    if row.get("status") != "supported" or not row.get("evidence"):
        return None
    by_role = {
        role: [ref["excerpt"] for ref in row["evidence"] if ref.get("role") == role]
        for role in ("old", "new", "official")
    }
    # An explicit release note can establish prior behaviour by itself.
    old = by_role["old"]
    new = by_role["new"] or by_role["official"]
    all_quotes = [*old, *by_role["new"], *by_role["official"]]
    if symbol := _unquoted_identifier(row.get("change", ""), all_quotes):
        return f"引文未包含变更所指的技术标识 {symbol[:100]}，请打开对应定义。"
    if row.get("kind") == "effective":
        new = by_role["official"]
    if row.get("kind") == "version_fact" and not old:
        original = row.get("old_value", "").strip()
        if (
            original
            and not _GAPS.search(original)
            and not any(_PRIOR.search(q) for q in new)
            and not (_ABSENT.fullmatch(original) and any(_INTRO.search(q) for q in new))
        ):
            return "引文只支持新版陈述，没有给出旧版行为或明确的变更前后关系。"
        old = new
    change, conditions = row.get("change", ""), row.get("conditions", "")
    if labels:
        # Bare release numbers in "3.11 与 3.12 中" and "3.12 尚未生效" are
        # metadata only when they match a source label or an explicit quote.
        # Never ignore a measured quantity such as "3.12 秒".
        releases = {value for label in labels for value in _RELEASE.findall(label)}
        if releases:
            releases.update(v for quote in all_quotes for v in frame(quote).versions)
            if any(m[1] not in releases for m in _LABEL_IN_PROSE.finditer(change)):
                return "变更说明中的版本未能在所选版本或引文中核实。"
            change = _LABEL_IN_PROSE.sub(r"v\1", change)
    future = frame(change + " " + conditions).future
    for key, quotes, label in (("old_value", old, "旧版"), ("new_value", new, "新版")):
        value = row.get(key, "")
        reason = _check_side(value, quotes, future_qualified=key == "new_value" and future)
        if reason:
            return f"{label}字段与对应引文核对后发现{_GUARD_REASONS[reason]}。"
    if transition := _TRANSITION.search(change):
        for part, quotes in zip(transition.groups(), (old, new), strict=True):
            if quotes and frame(part).values and not values_supported(part, quotes):
                return "变更方向与分版本的引文不符。"
    if (
        _CURRENT.search(change)
        and new
        and all(frame(q).future for q in new)
        and not frame(change).future
    ):
        return "当前生效状态缺少依据，相关引文只说明了计划。"
    if (
        not _GAPS.search(change)
        and frame(change).values
        and not values_supported(change, [*old, *new, *by_role["official"]])
    ):
        return "变更说明中的数值或单位未能在所引版本中核实。"
    return None
