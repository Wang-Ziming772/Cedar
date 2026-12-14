"""Focused questions should not force a tutorial or a multi-section report."""

import pytest

from app.agent.nodes import _answer_plan_instruction, _mode_profile_instruction
from app.core.config import settings


def _state(**changes):
    return {
        "retrieval_mode": "documents",
        "target_document_ids": ["one"],
        "task_type": "source_lookup",
        "answer_sections": [],
        "original_question": "刚才给出的分数出自哪页？请附原文。",
        **changes,
    }


def test_one_file_location_keeps_source_boundary_and_drops_default_outline(monkeypatch):
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    for state in [
        _state(),
        _state(original_question="作者的 MRR@10 是多少？", answer_sections=["核心结论", "建议"]),
        _state(original_question="Which page shows the result?", task_type="analysis"),
    ]:
        mode = _mode_profile_instruction(state)
        assert "complete factual boundary" in mode and "Direct answer" in mode
        instruction = _answer_plan_instruction(state)
        assert "FOCUSED LOOKUP" in instruction and "source marker" in instruction


@pytest.mark.parametrize(
    "changes",
    [
        {"retrieval_mode": "hybrid"},
        {"target_document_ids": ["a", "b"]},
        {"intent": "summary"},
        {"answer_detail": "detailed"},
        {"original_question": "解释为什么这个数字与基线有差距，并给出页码。"},
        {"original_question": "Where does the paper discuss limitations? Explain in detail."},
        {"context_action": "translate"},
        {"original_question": "这篇论文解决了什么问题？", "answer_sections": ["背景", "方法"]},
    ],
)
def test_focus_does_not_override_other_tasks(changes):
    assert "FOCUSED LOOKUP" not in _answer_plan_instruction(_state(**changes))
