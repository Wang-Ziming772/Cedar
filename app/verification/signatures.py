"""Match a declared parameter addition to two unambiguous manual signatures."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.verification.comparison import Passage

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_API = rf"{_NAME}(?:\.{_NAME})*"
_SUBJECT = re.compile(rf"(?P<api>{_API})\.(?P<parameter>{_NAME})")
_API_SUBJECT = re.compile(rf"`?({_API})(?:\(\))?`?(?:\s+(?i:signature|parameters?|arguments?))?")
_API_CALL = re.compile(rf"(?<![\w.])({_API})[`*]*(?=\s*\()")
_API_SCOPE = re.compile(rf"(?i:\b(?:in|to|for)\b)[ \t-]+[`*]*({_NAME}(?:\.{_NAME})+)")
_QUALIFIER = r"(?i:(?:(?:keyword(?:-only)?|optional|named|positional(?:-only)?)\s+)*)"
_PARAMETER = r"(?i:parameters?|arguments?)\b"
_MARKED_NAME = rf"(?:-\s+)?[`*]*({_NAME})(?![A-Za-z0-9_]|\.[A-Za-z_])[`*]*"
_ADDED_PARAMETER = re.compile(
    rf"(?i:\b(?:adds?|added|introduces?|introduced)\s+(?:(?:the|an?)\s+)?)"
    rf"{_QUALIFIER}(?:{_MARKED_NAME}\s*{_QUALIFIER}{_PARAMETER}|{_PARAMETER}\s+{_MARKED_NAME})"
    rf"|(?:新增|引入)\s*{_MARKED_NAME}\s*(?:仅限关键字|关键字|可选|命名)?参数"
)
# Flattened release notes often announce an attribute and a matching parameter
# in one sentence. The attribute's owner is not the parameter's target function.
_COORDINATED_ADDITION = re.compile(
    rf"(?i:\b(?:add|added|introduce|introduced)\s+(?:the\s+)?)"
    rf"(?:-\s*)?[\x60*]*{_API}[\x60*]*\s*(?i:attribute|property)"
    rf"(?:\s+(?i:to)[ -]+[\x60*]*{_API}[\x60*]*)?\s*(?i:and\s+(?:the)?)\s*"
    rf"(?P<clause>{_MARKED_NAME}\s*{_PARAMETER}\s+(?i:to)[ -]+[\x60*]*{_API}\(\))"
)
_HYPOTHETICAL = re.compile(
    r"\b(?:will|might|would|could|may|not|never|future|proposed|plan|plans)\b|未|将|计划",
    re.IGNORECASE,
)
_STATEMENT_END = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])|[;；\n]")
_SIGNATURE_START = re.compile(
    rf"(?m)^[ \t]*(?:[-+*][ \t]+)?`*(?:(?:async[ \t]+)?def[ \t]+)?"
    rf"(?P<name>{_API})[ \t]*(?=\()"
)
_SIGNATURE_TRAILER = re.compile(r"[ \t`¶]+$")
# Documentation generators may wrap each argument, including / and *, in Markdown emphasis.
_DOC_EMPHASIS = re.compile(
    r"(?<=[(,])(\s*)\*(\*{0,2}[A-Za-z_][^,\n]*?|[*/])\*(?=\s*[,)]|$)"
)


def _signature(
    passages: list[Passage], api: str
) -> tuple[Passage, str, tuple[tuple[str, str], ...]] | None:
    found = None
    for passage in passages:
        for match in _SIGNATURE_START.finditer(passage.text):
            if match["name"] != api:
                # An unqualified API cannot be separated from other declarations of that name.
                if "." not in api and match["name"].endswith("." + api):
                    return None
                continue
            if found is not None:
                return None
            lines = passage.text[match.end() :].splitlines(keepends=True)
            end = match.end()
            for line in lines:
                end += len(line)
                raw = passage.text[match.start("name") : end]
                excerpt = _SIGNATURE_TRAILER.sub("", raw.rstrip())
                if len(excerpt) > 700:
                    return None
                arguments = excerpt[match.end() - match.start("name") :].removesuffix(":")
                if not arguments.endswith(")") and "->" not in arguments:
                    continue
                arguments = _DOC_EMPHASIS.sub(r"\1\2", arguments)
                try:
                    node = ast.parse(f"def _{arguments}:\n    pass").body[0]
                except (SyntaxError, ValueError):
                    continue
                if isinstance(node, ast.FunctionDef):
                    found = passage, excerpt, _parameters(node.args)
                    break
            else:
                return None
    return found


def _parameters(args: ast.arguments) -> tuple[tuple[str, str], ...]:
    parameters = [
        *((arg.arg, "positional-only") for arg in args.posonlyargs),
        *((arg.arg, "positional-or-keyword") for arg in args.args),
    ]
    if args.vararg:
        parameters.append((args.vararg.arg, "variadic-positional"))
    parameters.extend((arg.arg, "keyword-only") for arg in args.kwonlyargs)
    if args.kwarg:
        parameters.append((args.kwarg.arg, "variadic-keyword"))
    return tuple(parameters)


def parameter_signature_evidence(
    subject: str,
    change: str,
    references: list[dict],
    available: dict[str, Passage],
    old: list[Passage],
    new: list[Passage],
) -> list[tuple[Passage, str]]:
    """Return exact, complete signatures when a cited addition corroborates the pair."""
    parameters = {parameter for parameter, _ in _parameter_additions(change)}
    if len(parameters) != 1:
        return []
    parameter = parameters.pop()
    target = _SUBJECT.fullmatch(subject.strip("`"))
    if target and target["parameter"] == parameter:
        api = target["api"]
    else:
        label = _API_SUBJECT.fullmatch(subject)
        if not label:
            return []
        api = label[1]
    if not any(
        named_parameter == parameter
        and (set(_API_CALL.findall(statement)) | set(_API_SCOPE.findall(statement))) <= {api}
        for ref in references
        if ref["role"] in {"new", "official"}
        for named_parameter, statement in _cited_additions(
            available[ref["span_id"]], ref["excerpt"]
        )
    ):
        return []
    before = _signature(old, api)
    after = _signature(new, api)
    if not before or not after:
        return []
    old_args, new_args = before[2], after[2]
    new_names = {name for name, _ in new_args}
    if (
        parameter not in new_names
        or len(new_names) != len(new_args)
        or tuple(arg for arg in new_args if arg[0] != parameter) != old_args
    ):
        return []
    # A bare API name needs matching section context to avoid pairing unrelated declarations.
    if "." not in api and (not before[0].section or before[0].section != after[0].section):
        return []
    return [(before[0], before[1]), (after[0], after[1])]


def _parameter_additions(text: str) -> Iterator[tuple[str, str]]:
    for statement in _STATEMENT_END.split(text):
        if statement.rstrip().endswith(("?", "？")):
            continue
        for match in _COORDINATED_ADDITION.finditer(statement):
            if not _HYPOTHETICAL.search(statement[: match.start()]):
                yield match[2], match["clause"]
        for match in _ADDED_PARAMETER.finditer(statement):
            if not _HYPOTHETICAL.search(statement[: match.start()]):
                yield next(name for name in match.groups() if name), statement


def _cited_additions(passage: Passage, excerpt: str) -> Iterator[tuple[str, str]]:
    quoted = {name for name, _ in _parameter_additions(excerpt)}
    if not quoted:
        return
    # Treat the source's full sentence as authoritative when a draft gives a shorter quote.
    before, _, after = passage.text.partition(excerpt)
    start = _STATEMENT_END.split(before)[-1]
    end = _STATEMENT_END.split(after, maxsplit=1)[0]
    for name, statement in _parameter_additions(start + excerpt + end):
        if name in quoted:
            yield name, statement
