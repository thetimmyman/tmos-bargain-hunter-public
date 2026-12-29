"""Regression tests for scripts/llm_eval.py."""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "llm_eval.py"


def _load_llm_eval():
    spec = importlib.util.spec_from_file_location("llm_eval", _SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_merge_llm_overrides_preserves_model_with_and_without_thinking():
    mod = _load_llm_eval()
    base = {"model": "qwen3.8:27b", "thinking": False, "enabled": True, "max_per_hour": 30}

    only_model = mod.merge_llm_overrides(base, model="gemma4:27b", thinking=False)
    assert only_model["model"] == "gemma4:27b"
    assert only_model["thinking"] is False

    both = mod.merge_llm_overrides(base, model="gemma4:27b", thinking=True)
    assert both["model"] == "gemma4:27b"
    assert both["thinking"] is True

    only_thinking = mod.merge_llm_overrides(base, model=None, thinking=True)
    assert only_thinking["model"] == "qwen3.8:27b"
    assert only_thinking["thinking"] is True

    neither = mod.merge_llm_overrides(base, model=None, thinking=False)
    assert neither["model"] == "qwen3.8:27b"
    assert neither["thinking"] is False


def test_classify_separates_wrong_signals_from_adds_and_echo():
    mod = _load_llm_eval()

    # 1. Rejected listing rated as likely working -> "wrong" (NOT "adds")
    row_reject = {
        "decision": "reject",
        "feedback": None,
        "evaluation": {"damage": {"board_status": "claimed_broken"}, "risks": ["no power"], "flags": []},
    }
    verdict, notes = mod.classify(
        row_reject,
        {"board_functional_probability": 0.80, "concerns": ["missing power brick"]},
    )
    assert verdict == "wrong"
    assert any("rejected listing" in n for n in notes)

    # 2. Buyer marked false_positive ("Not a deal") and model stayed confident (>= 0.7) -> "wrong"
    row_fp_miss = {
        "decision": "match",
        "feedback": "false_positive",
        "evaluation": {"damage": {"board_status": "unknown"}, "risks": [], "flags": []},
    }
    verdict_fp, notes_fp = mod.classify(
        row_fp_miss,
        {"board_functional_probability": 0.85, "concerns": []},
    )
    assert verdict_fp == "wrong"
    assert any("missed" in n for n in notes_fp)

    # 3. Buyer marked false_positive and model caught it (< 0.5) -> "adds"
    verdict_hit, notes_hit = mod.classify(
        row_fp_miss,
        {"board_functional_probability": 0.25, "concerns": []},
    )
    assert verdict_hit == "adds"
    assert any("agrees" in n for n in notes_hit)

    # 4. Non-rejected listing with genuinely new concern -> "adds"
    row_review = {
        "decision": "review",
        "feedback": None,
        "evaluation": {"damage": {"board_status": "unknown"}, "risks": ["scratched lid"], "flags": []},
    }
    verdict_new, notes_new = mod.classify(
        row_review,
        {"board_functional_probability": 0.60, "concerns": ["water spill corrosion on motherboard"]},
    )
    assert verdict_new == "adds"
    assert any("new concerns" in n for n in notes_new)

    # 5. Model echoes deterministic pass -> "echo"
    verdict_echo, notes_echo = mod.classify(
        row_review,
        {"board_functional_probability": 0.65, "concerns": ["scratched chassis lid"]},
    )
    assert verdict_echo == "echo"
    assert notes_echo == []


def test_latency_p90_uses_nearest_rank_without_off_by_one():
    mod = _load_llm_eval()
    assert mod.latency_p90([5.0]) == 5.0
    assert mod.latency_p90([1.0, 10.0]) == 10.0
    assert mod.latency_p90([1.0, 2.0, 3.0, 4.0, 5.0]) == 5.0
    assert mod.latency_p90([float(i) for i in range(1, 11)]) == 9.0
    assert mod.latency_p90([float(i) for i in range(1, 12)]) == 10.0


async def test_run_applies_model_override_and_tallies_all_verdict_categories(monkeypatch, capsys):
    mod = _load_llm_eval()

    rows = [
        {
            "id": "L1", "search_id": 1, "decision": "review", "tier": "review", "score": 55,
            "feedback": None, "evaluation": {"damage": {"board_status": "unknown"}, "risks": [], "flags": []},
            "title": "Echo laptop", "condition": "Used", "condition_description": "", "aspects": {},
            "description": "", "price": 100, "current_bid": None, "shipping_cost": 10,
        },
        {
            "id": "L2", "search_id": 1, "decision": "reject", "tier": None, "score": 10,
            "feedback": None, "evaluation": {"damage": {"board_status": "claimed_broken"}, "risks": [], "flags": []},
            "title": "Broken laptop", "condition": "For parts", "condition_description": "", "aspects": {},
            "description": "", "price": 50, "current_bid": None, "shipping_cost": 0,
        },
        {
            "id": "L3", "search_id": 1, "decision": "match", "tier": "strong", "score": 70,
            "feedback": "false_positive", "evaluation": {"damage": {"board_status": "unknown"}, "risks": [], "flags": []},
            "title": "Buyer rejected laptop", "condition": "Used", "condition_description": "", "aspects": {},
            "description": "", "price": 120, "current_bid": None, "shipping_cost": 0,
        },
        {
            "id": "L4", "search_id": 1, "decision": "review", "tier": "review", "score": 50,
            "feedback": None, "evaluation": {"damage": {"board_status": "unknown"}, "risks": [], "flags": []},
            "title": "Timeout laptop", "condition": "Used", "condition_description": "", "aspects": {},
            "description": "", "price": 90, "current_bid": None, "shipping_cost": 0,
        },
    ]

    class _FakeCursor:
        def __init__(self, data: list[dict[str, Any]]):
            self._data = data

        async def fetchall(self):
            return self._data

    class _FakeConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, sql: str, params=None):
            if "FROM settings" in sql:
                return _FakeCursor([])
            return _FakeCursor(rows)

    class _FakePool:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def connection(self):
            return _FakeConn()

    seen_models: list[str] = []

    async def _fake_analyse(cfg, listing, evaluation):
        seen_models.append(cfg["model"])
        lid = listing["id"]
        if lid == "L1":
            return {"board_functional_probability": 0.65, "concerns": []}
        if lid == "L2":
            return {"board_functional_probability": 0.85, "concerns": []}
        if lid == "L3":
            return {"board_functional_probability": 0.20, "concerns": []}
        raise TimeoutError("upstream llm timed out")

    monkeypatch.setattr(mod.db, "make_pool", lambda: _FakePool())
    monkeypatch.setattr(mod.llm, "analyse", _fake_analyse)

    args = argparse.Namespace(n=4, model="custom-eval-model:latest", store=False, thinking=False)
    await mod.run(args)

    assert seen_models == ["custom-eval-model:latest"] * 4
    out = capsys.readouterr().out
    assert "model custom-eval-model:latest" in out
    assert "adds signal 1 / 4" in out
    assert "echoes 1" in out
    assert "wrong 1" in out
    assert "errors 1" in out
