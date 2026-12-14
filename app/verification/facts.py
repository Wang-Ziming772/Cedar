"""Conservative, deterministic checks shared by answers and experiment records.

A numeric match is necessary, but a value in another row is not supporting evidence.
Only literal entailments and tightly scoped equivalents are accepted here. The
caller can ask a bounded reviewer to resolve genuinely ambiguous matches.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

Status = Literal["supported", "conflict", "insufficient", "unchecked"]
_DIGITS = r"[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[+\-−]?\.\d+"
_NUMBER = re.compile(
    rf"(?<![a-zA-Z\d_@.])(?P<n>{_DIGITS})(?!\d|[.]\d)\s*"
    r"(?P<u>percentage points?|percent|milliseconds?|microseconds?|seconds?|minutes?|hours?|"
    r"msecs?|secs?|mins?|hrs?|ms|us|μs|ns|s|h|[kmgt]i?b|bytes?|tokens?|queries|steps?|"
    r"百分点|个百分点|百分比|小时|分钟|毫秒|微秒|纳秒|秒钟?|分|字节|个?词元|万|亿|次|倍|%|×)?"
    r"(?![a-zA-Z_])",
    re.I | re.ASCII,
)
_UNIT = {
    **{k: ("time", Decimal(1)) for k in ("s", "second", "seconds", "sec", "secs", "秒", "秒钟")},
    **{
        k: ("time", Decimal(".001"))
        for k in ("ms", "msec", "msecs", "毫秒", "millisecond", "milliseconds")
    },
    **{
        k: ("time", Decimal(".000001")) for k in ("us", "μs", "微秒", "microsecond", "microseconds")
    },
    **{k: ("time", Decimal(".000000001")) for k in ("ns", "纳秒")},
    **{k: ("time", Decimal(60)) for k in ("min", "mins", "minute", "minutes", "分钟")},
    **{k: ("time", Decimal(3600)) for k in ("h", "hr", "hrs", "hour", "hours", "小时")},
    **{k: ("bytes", Decimal(1)) for k in ("byte", "bytes", "字节")},
    **{k: ("ratio", Decimal(".01")) for k in ("%", "percent", "百分比")},
    **{
        k: ("points", Decimal(1))
        for k in ("个百分点", "百分点", "percentage points", "percentage point")
    },
    **{k: ("times", Decimal(1)) for k in ("倍", "×")},
    **{k: ("tokens", Decimal(1)) for k in ("token", "tokens", "词元", "个词元")},
    "万": ("number", Decimal(10_000)),
    "亿": ("number", Decimal(100_000_000)),
    "次": ("number", Decimal(1)),
    "分": ("number", Decimal(1)),
    "": ("number", Decimal(1)),
}
for _i, _prefix in enumerate("kmgt", 1):
    _UNIT[_prefix + "b"] = ("bytes", Decimal(1000**_i))
    _UNIT[_prefix + "ib"] = ("bytes", Decimal(1024**_i))

_METRIC = re.compile(
    r"(?<![a-z0-9])(?:mrr|ndcg|recall|precision|[rp](?=\s*[@-]\s*\d)|map|f1|"
    r"acc(?:uracy)?|bleu|rouge-l)(?:\s*[@-]\s*\d+k?)?(?![a-z0-9])",
    re.I | re.ASCII,
)
_VERSION = re.compile(
    r"(?:(?<![a-z0-9])v(?:ersion)?\s*|版本\s*v?|(?<![a-z])pre[- ](?=\d+\.\d+)|"
    r"(?<![a-z0-9])(?:python|pandas|django|rust|go|sqlite|numpy|tidb|java|node\.js|"
    r"postgresql|mysql|linux|release)\s+v?(?=\d+\.\d+))"
    r"(\d+(?:\.\d+){0,3}(?:[-+][a-z0-9]+(?:[.-][a-z0-9]+)*)?)"
    r"(?![a-z0-9_]|\.\d)|(?<![a-z0-9.])(\d+\.\d+\.\d+)(?![a-z0-9]|\.\d)"
    r"|(?<![a-z0-9.])(\d+\.\d+)(?=\s*(?:版本|版中|中|新增|引入|发布|手册|文档|已(?:经|启用)|开始支持))",
    re.I | re.ASCII,
)
_OBJECT = re.compile(
    r"(?<![a-z0-9])(?:c(?:\+\+|#)|qwen[\w.+-]*|(?:mono)?t5[-_ ](?:base|large|small|\d+b)|"
    r"(?:mono)?bert[\s_-]*(?:base|large)|colbert(?:v2|l2)?|(?:m)?contriever(?:ft)?|"
    r"bm25|bge[-\w.]+|dpr|hyde|ance|rag-(?:token|seq(?:uence)?)|llama[\w.-]*|"
    r"gpt[-\w.]+|[A-Za-z][A-Za-z0-9_-]*(?:[-_]\d+(?:\.\d+)?[bm]))(?![a-z0-9])"
    r"|(?:模型|实验|系统|\b(?:model|experiment|system)\b)\s*[-:]?\s*([a-z0-9][a-z0-9_-]{0,31})"
    r"|(?<![a-z0-9])([a-z0-9]+)\s*(?:模型|系统)",
    re.I | re.ASCII,
)
_DATASET = re.compile(
    r"(?<![a-z0-9])(?:ms[ _-]?marco|miracl|mteb|beir|squad|nq|natural questions|"
    r"triviaqa|robust04|trec(?:[ _-]?(?:dl|car))?\d*|fever|imagenet|cifar-?\d+|mmlu|"
    r"mnist|dl19|dl20|dataset [a-z0-9]+)(?![a-z0-9])",
    re.I | re.ASCII,
)
_SPLIT = re.compile(
    r"(?:开发集|验证集|测试集|训练集|(?<![a-z])(?:dev(?:elopment)?|validation|eval|test|train(?:ing)?)"
    r"(?:\s+set)?(?![a-z]))",
    re.I | re.ASCII,
)
_FIELD = {
    "read_timeout": r"读(?:取)?超时|read[\s_-]*timeout",
    "connect_timeout": r"连接超时|connect(?:ion)?[\s_-]*timeout",
    "timeout": r"超时|timeout",
    "latency": r"延迟|时延|耗时|latency|elapsed",
    "memory": r"显存|内存|memory|vram",
    "default": r"默认|default",
    "batch": r"批大小|batch[\s_-]*size",
    "recall": r"召回率|\brecall\b",
    "accuracy": r"准确率|正确率|\baccuracy\b",
    "score": r"得分|分数|\bscore\b",
    "cache": r"缓存|\bcach(?:e|ing)",
    "retries": r"重试|\bretr(?:y|ies)\b",
    "speed": r"速度|吞吐|throughput",
    "supported": r"支持|support",
    "enabled": r"启用|开启|禁用|关闭|enabled?|disabled?",
}
_DEFAULT_CONDITION = re.compile(
    r"(?<![a-z])(?:if|when)\s+(?:[a-z0-9_.]+\s+)?(?:is\s+)?not\s+(?:explicitly\s+)?"
    r"(?:overridden|specified|set|supplied|provided)\b|"
    r"(?:若|如|当)?未(?:显式)?(?:提供|指定|设置|覆写|覆盖|传入)",
    re.I,
)
_NEG = re.compile(
    r"并非|不能|无法|未(?:曾|能)?(?:启用|开启|使用|支持|生效|达到|增加|降低|通过)|"
    r"不(?:再)?(?:支持|启用|开启|使用|允许|会|能|是|生效|提高|增加)|禁用|关闭|禁止|拒绝|"
    r"(?<![a-z])(?:not|never|no longer|cannot|without|disabled?|unsupported|false|"
    r"forbidden|prohibited|doesn['’]t|isn['’]t)(?![a-z])",
    re.I,
)
_FUTURE = re.compile(
    r"未来|计划|将(?:会|在|于|要|被|成为|改为|默认)|预计|拟在|下一版|尚未生效|预览|\bpreview\b|"
    r"\b(?:will|planned?|proposed|future|upcoming|scheduled|next release|intend(?:ed)?)\b",
    re.I,
)
_UNIVERSAL = re.compile(
    r"所有(?:模型|环境|版本|数据集|任务|情况|实验)|任何(?:模型|数据集|情况)|无一例外|一律|总是|"
    r"\b(?:always|every (?:model|task)|all (?:models|datasets|cases)|universally)\b",
    re.I,
)
_DOWN = re.compile(
    r"下降|降低|减少|缩短|更低|\b(?:fell|decrease[ds]?|reduced?|lower|dropped)\b", re.I
)
_UP = re.compile(r"上升|提高|增加|提升|更高|\b(?:rose|increase[ds]?|higher|improve[ds]?)\b", re.I)
_LIMIT = re.compile(r"(?:\b(?:only|single)\b|仅(?:在|限|对)|单(?:次|个|一)|一次实验)", re.I)
_UNKNOWN = re.compile(
    r"已读范围|未找到|未能核实|尚不明确|资料不足|无法(?:确定|确认|判断)|没有足够|不确定|"
    r"excerpts checked do not show|"
    r"\b(?:unclear|unknown|cannot (?:tell|confirm|verify)|not found|insufficient evidence)\b",
    re.I,
)


# A number and a label only establish a measurement. Comparisons, mechanisms,
# extrapolations and extra predicates need their own supporting text.
_CONTRAST = re.compile(
    r"(?:[,，]\s*(?:并非|并不是|而不是|不是|(?:but\s+)?not\b)|而非|"
    r"\b(?:rather than|instead of)\b)",
    re.I,
)
_CONTEXT = re.compile(
    r"包含|包括|计入|排除|加上|不计|不含|未计|不算|端到端|"
    r"(?<![a-z])(?:includ(?:e[ds]?|ing)|exclud(?:e[ds]?|ing)|end[- ]to[- ]end)(?![a-z])",
    re.I,
)
_EXTENDED = re.compile(
    r"优于|超过|胜过|击败|最佳|最强|领先|首次|唯一|最高|最低|因为|因此|从而|因而|所以|"
    r"由于|得益于|意味着|证明|表明|说明了|证实|刷新|显著|统计|足以|可用于|适用于|"
    r"无需|不需要|不依赖|未(?:采用|使用)|条件下|并且|且能|并能|同时|也能|并[可支取]|"
    r"已经解决|就能|归功于|依靠|基于|仅用|仅为|只用|[，,]\s*(?:可|能|只|这|仍|使|但|而|是)|"
    r"(?<![a-z])(?:best|worse|better|only|than|beats?|most|least|highest|lowest|"
    r"significant(?:ly)?|proves?|because|since|caused?|thus|therefore|implies|demonstrates?|"
    r"showing|suggests?|outperforms?|with(?:out)?|under|and also|whereas|although)(?![a-z])",
    re.I,
)


def needs_semantics(text: str) -> bool:
    return bool(_EXTENDED.search(text) or _CONTEXT.search(text) or _CONTRAST.search(text))


def normal(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("−", "-").split())


def is_measurement_axis(text: str) -> bool:
    """Allow a parenthesized column name without discarding extra conditions."""
    body = normal(text)
    rest = body
    for pattern in (_DATASET, _METRIC, _SPLIT):
        rest = pattern.sub(" ", rest)
    rest = re.sub(r"(?<![a-z])top[- ]?\d+(?![a-z0-9])|准确率|召回率|时延|延迟|吞吐量", " ", rest)
    return bool(body and rest != body and not rest.strip(" ,/·:、"))


def _name(key: str) -> str:
    return re.sub(r"[\s_-]", "", key.strip(".:"))


@dataclass(frozen=True, slots=True)
class Quantity:
    dimension: str
    value: Decimal
    raw: str


def quantity(number: str, unit: str) -> Quantity:
    raw = normal(number + unit)
    if len(number) > 50:
        raise ValueError("Value too long")
    value = Decimal(normal(number).replace(",", ""))
    key = normal(unit)
    dimension, multiplier = _UNIT.get(key, (key, Decimal(1)))
    if not value.is_finite() or abs(value) > Decimal("1e24"):
        raise ValueError("Value outside the checked range")
    return Quantity(dimension, value * multiplier, raw)


def extract_values(text: str) -> tuple[Quantity, ...]:
    """Ignore page references, paper versions, model names and metric cutoffs."""
    text = normal(text)
    for pattern in (_VERSION, _METRIC, _OBJECT, _DATASET):
        text = pattern.sub(" ", text)
    text = re.sub(
        r"(?:(?:table|figure|fig\.?|page|p\.|section|表格?|图)\s*\d+(?:\.\d+)?|"
        r"第\s*\d+(?:\.\d+)?\s*[页章节组行列])",
        " ",
        text,
    )
    out = []
    for found in _NUMBER.finditer(text):
        try:
            out.append(quantity(found["n"], found["u"] or ""))
        except (InvalidOperation, ValueError):
            continue
    return tuple(out)


@dataclass(frozen=True)
class Frame:
    objects: frozenset[str]
    versions: frozenset[str]
    datasets: frozenset[str]
    splits: frozenset[str]
    metrics: frozenset[str]
    fields: frozenset[str]
    values: tuple[Quantity, ...]
    negative: bool
    future: bool
    universal: bool
    trend: int

    @property
    def critical(self) -> bool:
        return bool(
            self.values
            or self.versions
            or self.metrics
            or self.trend
            or self.universal
            or self.future
            or self.negative
            or self.fields.intersection({"default", "supported", "enabled"})
        )

    def public(self) -> dict:
        return {
            "objects": sorted(self.objects),
            "versions": sorted(self.versions),
            "datasets": sorted(self.datasets),
            "splits": sorted(self.splits),
            "metrics": sorted(self.metrics),
            "fields": sorted(self.fields),
            "values": [value.raw for value in self.values[:12]],
            "negated": self.negative,
            "future": self.future,
            "universal": self.universal,
            "trend": self.trend,
        }


def split_positions(text: str) -> list[tuple[int, str]]:
    """Return ordered, canonical column labels with offsets into normal(text)."""
    result = []
    for part in _SPLIT.finditer(normal(text)):
        s = part[0]
        if s.startswith(("dev", "开发", "验证", "val")):
            label = "dev"
        elif s.startswith(("测试", "test")):
            label = "test"
        elif s.startswith("eval"):
            label = "eval"
        else:
            label = "train"
        result.append((part.start(), label))
    return result


def frame(text: str) -> Frame:
    body = normal(text)
    subjects = set()
    for found in _OBJECT.finditer(body):
        item = _name(found[1] or found[2] or found[0])
        if item not in {"is", "of", "in", "on", "the", "was", "model", "with", "for", "and"}:
            subjects.add(item)
    fields = {name for name, pattern in _FIELD.items() if re.search(pattern, body, re.ASCII)}
    splits = {label for _, label in split_positions(body)}
    return Frame(
        frozenset(subjects),
        frozenset(m[1] or m[2] or m[3] for m in _VERSION.finditer(body)),
        frozenset(_name(m[0]).replace("naturalquestions", "nq") for m in _DATASET.finditer(body)),
        frozenset(splits),
        frozenset(re.sub(r"\s+", "", m[0]) for m in _METRIC.finditer(body)),
        frozenset(fields),
        extract_values(body),
        bool(_NEG.search(_DEFAULT_CONDITION.sub("", body) if "default" in fields else body)),
        bool(_FUTURE.search(body)),
        bool(_UNIVERSAL.search(body)),
        int(bool(_UP.search(body))) - int(bool(_DOWN.search(body))),
    )


@dataclass(frozen=True)
class Finding:
    status: Status
    reason: str
    locked: bool = False


def _key(value: Quantity) -> tuple[str, Decimal]:
    return value.dimension, value.value


def _equivalent(value: Quantity, candidates: tuple[Quantity, ...], *, ratio: bool) -> bool:
    for ref in candidates:
        if _key(ref) == _key(value):
            return True
        if (
            ratio
            and {ref.dimension, value.dimension} == {"number", "ratio"}
            and ref.value == value.value
            and 0 <= value.value <= 1
        ):
            return True
    return False


def _conflicting_scope(claim: Frame, proof: Frame) -> str | None:
    for name in ("objects", "versions", "datasets", "splits", "metrics"):
        wanted, available = getattr(claim, name), getattr(proof, name)
        if wanted and available and wanted.isdisjoint(available):
            return name
    for attribute in (
        {"read_timeout", "connect_timeout"},
        {"latency", "memory", "timeout", "batch", "retries", "speed"},
        {"recall", "accuracy"},
    ):
        a, b = claim.fields & attribute, proof.fields & attribute
        if a and b and a.isdisjoint(b):
            return "field"
    return None


def check_fragment(claim_text: str, evidence: str) -> Finding:
    """Verify one fact against a *single* sentence or row, never pooled source text."""
    claim_text = claim_text.strip(" \t\r\n。；.!,，：:*_")
    c, e = frame(claim_text), frame(evidence)
    if not claim_text or _UNKNOWN.search(claim_text):
        return Finding("unchecked", "qualified")
    shared = c.fields & e.fields or c.metrics & e.metrics or c.objects & e.objects
    if mismatch := _conflicting_scope(c, e):
        return Finding("insufficient", "different_" + mismatch, True)
    if c.universal and not e.universal:
        return Finding("insufficient", "overgeneralized", True)
    if (c.future != e.future) and (shared or "default" in c.fields):
        return Finding("conflict", "effective_date", True)
    if shared and (c.negative != e.negative):
        # "This is metric A, not metric B" does not negate the first clause.
        # A single polarity bit cannot adjudicate these compound statements.
        if _CONTRAST.search(claim_text) or _CONTRAST.search(evidence):
            return Finding("insufficient", "joint_review")
        return Finding("conflict", "polarity", True)
    if shared and c.trend and c.trend == -e.trend:
        return Finding("conflict", "direction", True)
    if len(claim_text) >= 4 and normal(claim_text) == normal(
        evidence.strip(" \t\r\n。；.!,，：:*_")
    ):
        return Finding("supported", "verbatim", True)
    if c.values:
        matched = all(
            _equivalent(value, e.values, ratio=bool(c.metrics & e.metrics)) for value in c.values
        )
        if not matched:
            if shared and len(c.values) == 1 and len(e.values) == 1:
                reason = "unit" if c.values[0].dimension != e.values[0].dimension else "value"
                return Finding("conflict", reason, True)
            return Finding("insufficient", "missing_value")
    comparable = all(
        getattr(c, key).issubset(getattr(e, key))
        for key in ("objects", "versions", "datasets", "splits", "metrics", "fields")
    )
    if not comparable:
        return Finding("insufficient", "scope_missing")
    if any(
        len(getattr(e, key)) > 1 and getattr(c, key) != getattr(e, key)
        for key in ("objects", "versions", "datasets", "splits", "metrics")
    ):
        return Finding("insufficient", "ambiguous_row")
    if (
        c.values
        and len(c.values) == len(e.values) == 1
        and (c.metrics & e.metrics or c.fields & e.fields - {"default", "enabled", "supported"})
        and not (c.trend and not e.trend)
        and not needs_semantics(claim_text)
        and len(evidence) < 260
        and not (c.universal and _LIMIT.search(evidence))
    ):
        return Finding("supported", "quantity", True)
    return Finding("insufficient", "semantic_review")


def values_supported(text: str, quotes: list[str]) -> bool:
    """Second barrier after a model review. A reviewer cannot invent a value."""
    c = frame(text)
    proof = frame(" ".join(quotes))
    return all(
        _equivalent(value, proof.values, ratio=bool(c.metrics & proof.metrics))
        for value in c.values
    )
