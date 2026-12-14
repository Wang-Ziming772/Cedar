"""The independent model cannot approve swapped or incompatible technical values."""

import pytest

from app.verification.engine import _review


def judge(old="默认读取超时 30 秒", new="默认读取超时 60 秒", **updates):
    row = {
        "id": "r",
        "subject": "read_timeout",
        "change": "默认读取超时调整",
        "old_value": "30 秒",
        "new_value": "60 秒",
        "status": "supported",
        "kind": "comparison",
        "evidence": [{"role": "old", "excerpt": old}, {"role": "new", "excerpt": new}],
        **updates,
    }
    queries = _review([row], {"checks": [{"id": "r", "status": "supported", "reason": "model"}]})
    return row["status"], row["assertions"][0]["reason"], queries


@pytest.mark.parametrize(
    "updates",
    [
        {"old_value": "60 秒", "new_value": "30 秒"},
        {"new_value": "60 毫秒"},
        {"new_value": "600 秒"},
        {"change": "默认值由 60 秒改为 30 秒"},
        {"change": "值从 30 秒变为 180 秒"},
        {"new": "默认连接超时 60 秒", "new_value": "默认读取超时 60 秒"},
        {"new": "未来将默认读取超时设为 60 秒"},
        {"new": "不再支持缓存", "new_value": "支持缓存"},
        {"new": "false", "new_value": "true"},
        {"new": "v1.1 读取超时 60 秒", "new_value": "v1.2 读取超时 60 秒"},
    ],
)
def test_disagreement_downgrades_and_requests_one_focused_lookup(updates):
    status, reason, queries = judge(**updates)
    assert status == "unverified" and reason != "model" and queries == ["read_timeout"]


@pytest.mark.parametrize(
    "updates",
    [
        {"old_value": "30,000 毫秒"},
        {"change": "从 30 秒改为 60 秒"},
        {"new": "未来将默认读取超时设为 60 秒", "conditions": "下一版计划生效"},
        {"new": "Default read timeout is 1 minute", "new_value": "60 秒"},
        {"new": "默认读取超时 60 秒", "new_value": "当前默认读取超时 60 秒"},
    ],
)
def test_supported_values_and_qualified_future_are_preserved(updates):
    assert judge(**updates) == ("supported", "model", [])


def test_release_context_is_not_a_quantity_and_conditions_are_not_negation():
    old = 'If not overridden by the isolation_level parameter, the default is "DEFERRED".'
    new = "In Python 3.12, this is currently the default value of autocommit."
    status, _, _ = judge(
        old=old,
        new=new,
        change="3.12 中默认仍使用 pre-3.12 的事务控制规则。",
        old_value="默认 DEFERRED",
        new_value="autocommit 默认设置",
    )
    assert status == "supported"
    assert (
        judge(
            old=old,
            new="Default read timeout is 3.12 seconds.",
            old_value="默认 DEFERRED",
            new_value="读取超时 3.13 秒",
        )[0]
        == "unverified"
    )
    assert (
        judge(
            new="If not overridden, caching is disabled by default.",
            new_value="默认启用缓存",
        )[0]
        == "unverified"
    )
    assert (
        judge(
            new="New in Python 3.12: the read timeout is 60 seconds.",
            new_value="Python 3.13 读取超时 60 秒",
        )[0]
        == "unverified"
    )


def test_preview_wording_and_currently_stable_are_different():
    text = "Go 1.21 includes a preview of a feature for a future version of Go."
    assert judge(new=text, new_value="Go 1.21 preview")[0] == "supported"
    assert (
        judge(new="Go 1.21 enables a preview by default.", new_value="Go 1.21 默认启用")[0]
        == "unverified"
    )


def test_exact_wrap_recovery_cannot_invent_missing_text():
    from app.verification.comparison import exact_excerpt

    source = "An API is\nnot  enabled by default."
    assert exact_excerpt("is not enabled", source) == "is\nnot  enabled"
    assert exact_excerpt("is enabled", source) is None
    assert exact_excerpt("is not enabled", source + "\n" + source) is None
    assert exact_excerpt("still off", "still - off") is None
    assert exact_excerpt("rate -5", "rate 5") is None
    assert exact_excerpt("q p", "q\n" + " " * 800 + "p") is None


def test_repair_cannot_discard_a_well_sourced_draft_or_hide_counterevidence():
    from app.verification.engine import _prefer_attempt

    def proposal(subject, status, roles=()):
        return {
            "subject": subject,
            "status": status,
            "evidence": [{"source_version_id": k, "role": k} for k in roles],
        }

    original = [
        proposal("api.version", "supported", ["new", "official"]),
        proposal("api.default", "supported", ["old", "new"]),
    ]
    loss = [
        proposal("api.version", "unverified"),
        proposal("api.default", "supported", ["old", "new"]),
    ]
    assert not _prefer_attempt(original, loss)
    assert _prefer_attempt(loss, original)
    assert _prefer_attempt(original, [{**loss[0], "counterevidence": True}])
    assert _prefer_attempt(original, [proposal("api.default", "conflict", ["new", "old"])])
    assert not _prefer_attempt(original, [original[0]] * 4)
    assert not _prefer_attempt(
        original, [proposal("api.version", "supported", ["new"]), original[1]]
    )


def test_insufficient_roles_do_not_echo_a_positive_model_reason():
    row = {
        "id": "a",
        "status": "unverified",
        "kind": "comparison",
        "subject": "api.key",
        "change": "default unchanged",
        "proposed_supported": True,
        "evidence": [{"role": "new", "excerpt": "Default is enabled."}],
    }
    query = _review([row], {"checks": [{"id": "a", "status": "supported", "reason": "all good"}]})
    assert query == ["api.key"] and row["status"] == "unverified"
    assert "缺少" in row["assertions"][0]["reason"]


def test_new_release_alone_does_not_establish_old_independent_value():
    from app.verification.version_guard import version_gap

    row = {
        "status": "supported",
        "kind": "version_fact",
        "change": "缓存默认开启",
        "old_value": "旧版需要从网络拉取",
        "new_value": "缓存默认开启",
        "evidence": [{"role": "new", "excerpt": "缓存默认开启。"}],
    }
    assert "旧版行为" in version_gap(row)
    assert version_gap({**row, "old_value": ""}) is None
    assert (
        version_gap(
            {
                **row,
                "change": "新增缓存选项",
                "old_value": "不存在",
                "evidence": [{"role": "new", "excerpt": "本版本新增缓存选项，默认开启。"}],
            }
        )
        is None
    )


def test_uncited_symbol_is_not_verified_by_an_unrelated_numeric_match():
    new = "The new timeout defaults to 60 seconds; CustomSettingWarning was removed."
    assert judge(new=new, change="默认超时改为 60 秒，移除 CustomSettingWarning")[0] == "supported"
    for name in ("CustomSettingWarnings", "Client.timeout_ms", "timeout_s", "NEW_LIMIT"):
        status, reason, _ = judge(new=new, change=f"默认超时改为 60 秒，移除 {name}")
        assert status == "unverified" and name in reason


def test_release_pair_in_change_does_not_pass_through_unrelated_versions_or_quantities():
    from app.verification.version_guard import version_gap

    row = {
        "status": "supported",
        "kind": "comparison",
        "change": "3.11 与 3.12 中默认超时均为 6 秒",
        "old_value": "6 秒",
        "new_value": "6 秒",
        "evidence": [
            {"role": role, "excerpt": "The default timeout is 6 seconds."}
            for role in ("old", "new")
        ],
    }
    labels = ("v3.11", "Python 3.12")
    assert version_gap(row, labels=labels) is None
    assert version_gap({**row, "change": "3.12 尚未引入缓存"}, labels=labels) is None
    for bad in ["3.10 与 3.12 中默认超时均为 6 秒", "3.13 中默认超时为 6 秒"]:
        assert "版本" in version_gap({**row, "change": bad}, labels=labels)
    for bad in ["3.11 与 3.12 中默认超时均为 3.12 秒", "默认超时为 3.11 与 3.12 秒"]:
        assert "数值" in version_gap({**row, "change": bad}, labels=labels)


def test_removal_does_not_establish_previous_absence():
    from app.verification.version_guard import version_gap

    row = {
        "status": "supported",
        "kind": "version_fact",
        "change": "本版移除缓存参数",
        "old_value": "无此参数",
        "evidence": [{"role": "new", "excerpt": "本版移除缓存参数。"}],
    }
    assert "旧版行为" in version_gap(row)


def test_joint_release_note_recovers_literal_signatures_only_when_the_target_agrees():
    from app.verification.comparison import Passage, checked_rows

    old = Passage("o", "old", "v1", "demo.open(*path*,*wait=3*)", "", 0, {})
    new = Passage("n", "new", "v2", "demo.open(*path*,*wait=3*,***,*delay=0*)", "", 0, {})
    for api, expected in [("demo.open", {"old", "new", "official"}), ("demo.write", {"official"})]:
        note = (
            "Add the - \x60demo.Handle.delay\x60attribute to- \x60demo.Handle\x60and "
            f"the- *delay*parameter to- \x60{api}()\x60to control the delay."
        )
        page = Passage("a", "official", "website", note, "", 0, {})
        result = checked_rows(
            [
                {
                    "subject": "demo.open.delay",
                    "change": "新增 delay 参数及 Handle.delay 属性",
                    "kind": "version_fact",
                    "status": "supported",
                    "evidence": [{"id": "a", "quote": note}],
                }
            ],
            {"a": page},
            old=[old],
            new=[new],
        )
        assert {e["role"] for e in result[0]["evidence"]} == expected
