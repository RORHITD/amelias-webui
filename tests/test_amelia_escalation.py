"""Paid rungs assist a local build only under "Both", cheapest first, capped.

See api/amelia_escalation.py.
"""

from __future__ import annotations

import pytest

import api.amelia_escalation as esc


def _headers(pool="both", cap="best", payer="signed-token"):
    h = {}
    if pool is not None:
        h["X-Amelia-Pool"] = pool
    if cap is not None:
        h["X-Amelia-Rung-Cap"] = cap
    if payer is not None:
        h["X-Amelia-Payer"] = payer
    return h


# ── policy: fail closed ─────────────────────────────────────────────────────

def test_both_with_a_payer_and_a_cap_may_escalate():
    p = esc.policy_from_headers(_headers())
    assert p.escalation_allowed
    assert [r[0] for r in esc.ladder(p)] == ["fast", "builder", "best"]


@pytest.mark.parametrize("headers", [
    {},                                         # the phone straight to this computer
    _headers(pool="own"),                       # "Your computer only": never
    _headers(pool="house"),                     # unknown pool
    _headers(pool=None),
    _headers(payer=None),                       # nobody signed for the bill
    _headers(payer=""),
    _headers(cap=None),                         # no plan cap is no rung, not "uncapped"
    _headers(cap="ultra"),
    None,
])
def test_anything_short_of_that_never_escalates(headers):
    p = esc.policy_from_headers(headers)
    assert not p.escalation_allowed
    assert esc.next_rung(p, None) is None
    assert esc.fallback_entries(p, "http://127.0.0.1:8787", "s1") == []


def test_computer_only_never_escalates_even_with_everything_else_present():
    p = esc.policy_from_headers(_headers(pool="own", cap="best", payer="signed"))
    assert not p.escalation_allowed


def test_the_plan_cap_is_the_top_rung():
    p = esc.policy_from_headers(_headers(cap="builder"))
    assert [r[0] for r in esc.ladder(p)] == ["fast", "builder"]
    assert esc.next_rung(p, None) == ("fast", "Fast")
    assert esc.next_rung(p, "fast") == ("builder", "Builder")
    assert esc.next_rung(p, "builder") is None, "Best is above this plan"
    fast_only = esc.policy_from_headers(_headers(cap="fast"))
    assert esc.next_rung(fast_only, "fast") is None


def test_headers_are_read_case_insensitively_from_plain_dicts():
    p = esc.policy_from_headers({"x-amelia-pool": "both", "X-AMELIA-RUNG-CAP": "fast", "x-amelia-payer": "t"})
    assert p.escalation_allowed and p.cap == "fast"


# ── only local turns hand over ──────────────────────────────────────────────

def test_only_a_turn_on_this_computers_model_escalates():
    assert esc.is_local_turn("custom", "http://127.0.0.1:11434/v1")
    assert esc.is_local_turn("custom:ollama", "http://localhost:1234/v1")
    assert not esc.is_local_turn("custom", "http://192.168.1.5:11434/v1")
    assert not esc.is_local_turn("openrouter", "https://openrouter.ai/api/v1")
    # A turn already on a paid rung goes through this server's loopback
    # forwarder: that is Amelia's model, and must not restart the ladder.
    relay = esc.relay_base_url("http://127.0.0.1:8787", "s1")
    assert not esc.is_local_turn("custom", relay)


# ── why a turn ended unfinished (the engine's own phrases) ─────────────────

@pytest.mark.parametrize("result, reason", [
    ({"completed": False, "partial": True, "error": "Model generated invalid tool call: foo_bar"}, "tool_errors"),
    ({"completed": False, "partial": True, "error": "invalid JSON in tool arguments"}, "tool_errors"),
    ({"completed": False, "reason": "max_iterations_reached", "final_response": "partial"}, "out_of_steps"),
    ({"failed": True, "compression_exhausted": True}, "context"),
    ({"completed": False, "error": "Request timed out after 600s"}, "timeout"),
    ({"completed": False, "error": "content_policy_blocked"}, "refused"),
    ({"completed": False, "final_response": ""}, "empty"),
    ({"status": "partial", "final_response": "half done"}, "unfinished"),
])
def test_unfinished_turns_are_classified(result, reason):
    assert esc.classify_result(result) == reason


@pytest.mark.parametrize("result", [
    {"completed": True, "final_response": "done"},
    {"completed": False, "status": "cancelled"},
    {"completed": False, "interrupted": True, "error": "timed out"},
    None,
    "not a dict",
])
def test_finished_or_stopped_turns_are_not_struggles(result):
    assert esc.classify_result(result) is None


def test_the_engine_still_writes_the_phrases_we_read(tmp_path):
    """The classifier reads strings the engine writes. Pin the two that end a
    turn on tool trouble, against the engine source when it is present."""
    import pathlib

    candidates = [pathlib.Path.home() / ".hermes" / "hermes-agent"]
    import os
    if os.environ.get("HERMES_WEBUI_AGENT_DIR"):
        candidates.insert(0, pathlib.Path(os.environ["HERMES_WEBUI_AGENT_DIR"]))
    loop = next((c / "agent" / "conversation_loop.py" for c in candidates
                 if (c / "agent" / "conversation_loop.py").is_file()), None)
    if loop is None:
        pytest.skip("no engine source on this machine")
    src = loop.read_text(errors="ignore")
    assert "Model generated invalid tool call" in src


# ── loops ───────────────────────────────────────────────────────────────────

def test_the_same_call_three_times_is_a_loop():
    d = esc.LoopDetector()
    assert not d.observe("read_file", {"path": "a.html"})
    assert not d.observe("read_file", {"path": "a.html"})
    assert d.observe("read_file", {"path": "a.html"})


def test_alternating_repeats_count_and_argument_order_does_not_matter():
    d = esc.LoopDetector()
    seq = [("read_file", {"path": "a", "n": 1}), ("list_dir", {}), ("read_file", {"n": 1, "path": "a"}),
           ("list_dir", {})]
    assert not any(d.observe(n, a) for n, a in seq)
    assert d.observe("read_file", {"path": "a", "n": 1})


def test_progress_is_not_a_loop():
    d = esc.LoopDetector()
    for i in range(20):
        assert not d.observe("write_file", {"path": f"page{i}.html"})


# ── what the person reads, and what the next rung is told ──────────────────

def test_the_takeover_message_says_who_and_that_it_costs():
    m = esc.takeover_message("Fast", "loop")
    assert m.startswith("Your computer's model couldn't finish this")
    assert "Fast is taking over at its price." in m
    assert "kept repeating the same step" in m
    assert esc.climb_message("Fast", "Builder") == "Fast couldn't finish this either; Builder is taking over at its price."


def test_the_continuation_prompt_resumes_rather_than_restarts():
    p = esc.continuation_prompt("out_of_steps")
    assert "Continue the same task" in p and "do not redo finished steps" in p


# ── the engine's fallback chain ─────────────────────────────────────────────

def test_rungs_become_engine_fallback_entries_cheapest_first_with_no_real_key():
    p = esc.policy_from_headers(_headers(cap="builder"))
    entries = esc.fallback_entries(p, "http://127.0.0.1:8787/", "turn/with space")
    assert [e["model"] for e in entries] == ["fast", "builder"]
    assert all(e["provider"] == "custom" for e in entries)
    assert entries[0]["base_url"] == "http://127.0.0.1:8787/api/amelia/relay/turn%2Fwith%20space/v1"
    assert all(e["api_key"] == "amelia-relay" for e in entries), "the real credential is added by the forwarder"
