"""When the computer's own model cannot finish a build, Amelia's models step in.

Richy, 2026-12-14: a customer builds on the model they picked on their own
computer. If it cannot get the job done, Amelia's paid models assist
automatically, starting at the cheapest rung that can do it and climbing
Fast -> Builder -> Best (capped by the plan) while it struggles. Only under the
"Both" pool. "Your computer only" stays free and never escalates.

This module is the decision layer and is pure: it holds no keys, makes no
network calls and changes no state. The parts of a turn that act on it:

  * the policy for a turn comes from headers the API's relay put on the
    request (``policy_from_headers``). It fails closed: no header, an unknown
    pool, "own", or no payer token means no escalation, ever;
  * failures the ENGINE classifies mid-call (timeouts, empty or malformed
    replies, refusals, a model that is not there) are already handed to its
    own fallback chain, so the rungs are offered to it as fallback entries
    (``fallback_entries``) and it switches in place;
  * failures that END a turn unfinished (three bad tool calls, three bad tool
    argument blobs, running out of steps, an empty final answer, context too
    long) are read off the turn's result (``classify_result``), and the turn
    resumes on the next rung with ``continuation_prompt``;
  * a model repeating the same tool call is caught by ``LoopDetector`` from
    the tool callbacks, which the engine has no guard for;
  * the person is told, in the turn, who took over and that it costs
    (``takeover_message``).

The paid rungs are reached only through Amelia's API with this computer's
machine token (the relay that bills the account); no provider key is ever on
the computer. ``fallback_entries`` points the engine at a loopback address on
this server, which forwards to that relay, so the token never enters Hermes'
config. The relay itself is defined by the API contract and is not called
from here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

# Rungs, cheapest first. The ids are what the API's next-model answer names.
RUNGS: tuple[tuple[str, str], ...] = (
    ("fast", "Fast"),
    ("builder", "Builder"),
    ("best", "Best"),
)
_RUNG_IDS = [r[0] for r in RUNGS]
_RUNG_LABEL = dict(RUNGS)

# Headers the API's relay sets on a request it forwards to this computer.
# x-amelia-payer is the API's existing signed payer token (relayPayer.ts).
# The pool and cap names are provisional until the API contract is published.
PAYER_HEADER = "x-amelia-payer"
POOL_HEADER = "x-amelia-pool"
CAP_HEADER = "x-amelia-rung-cap"

POOL_OWN = "own"
POOL_BOTH = "both"


@dataclass(frozen=True)
class TurnPolicy:
    pool: str = ""
    cap: str | None = None
    payer: str | None = None

    @property
    def escalation_allowed(self) -> bool:
        """Only "Both", only with a payer the API signed, only with a rung."""
        return self.pool == POOL_BOTH and bool(self.payer) and bool(ladder(self))


def _header(headers, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
        if value is None:
            # Plain dicts are case-sensitive; HTTP header objects are not.
            for k, v in dict(headers).items():
                if str(k).lower() == name:
                    value = v
                    break
    except Exception:
        return ""
    return str(value or "").strip()


def policy_from_headers(headers) -> TurnPolicy:
    """The turn's escalation policy, from what the API's relay attached.

    Fails closed. A request the phone sent straight to this computer, or any
    request without the API's headers, is a turn that never escalates; a
    missing or unknown plan cap is no rung at all, never "uncapped".
    """
    pool = _header(headers, POOL_HEADER).lower()
    if pool not in (POOL_OWN, POOL_BOTH):
        pool = ""
    cap = _header(headers, CAP_HEADER).lower()
    return TurnPolicy(
        pool=pool,
        cap=cap if cap in _RUNG_IDS else None,
        payer=_header(headers, PAYER_HEADER) or None,
    )


def ladder(policy: TurnPolicy, start: str = "fast") -> list[tuple[str, str]]:
    """The rungs this turn may climb, from `start` up to the plan's cap."""
    if policy.cap not in _RUNG_IDS:
        return []
    top = _RUNG_IDS.index(policy.cap)
    first = _RUNG_IDS.index(start) if start in _RUNG_IDS else 0
    return [RUNGS[i] for i in range(first, top + 1)]


def next_rung(policy: TurnPolicy, current: str | None) -> tuple[str, str] | None:
    """The rung after `current` (None = still on the computer's model)."""
    if not policy.escalation_allowed:
        return None
    rungs = ladder(policy)
    if current is None:
        return rungs[0] if rungs else None
    ids = [r[0] for r in rungs]
    if current not in ids:
        return None
    i = ids.index(current)
    return rungs[i + 1] if i + 1 < len(rungs) else None


def is_local_turn(provider: str | None, base_url: str | None, model: str | None = None) -> bool:
    """Did this turn run on a model on this computer? Only those escalate:
    a turn already on one of Amelia's models has nothing to hand over."""
    from api.amelia_bots import runs_elsewhere

    if runs_elsewhere(model or ""):
        return False
    p = str(provider or "").strip().lower()
    if not (p == "custom" or p.startswith("custom:") or p in ("ollama", "lmstudio", "local")):
        return False
    try:
        parts = urlsplit(str(base_url or ""))
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    # A paid rung is reached through this server's own loopback forwarder;
    # that is Amelia's model, not the computer's, and must never restart the
    # ladder from the bottom.
    if parts.path.startswith(_RELAY_PATH):
        return False
    return parts.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1")


# ── Why a turn ended unfinished ─────────────────────────────────────────────
#
# The engine ends a turn with completed False / partial True and an error
# string it writes itself (agent/conversation_loop.py). These are its own
# phrases; a turn the person stopped is never a struggle.
_REASONS = (
    ("tool_errors", ("model generated invalid tool call", "invalid tool call", "invalid json")),
    ("out_of_steps", ("max_iterations_reached", "iteration budget", "error_near_max_iterations")),
    ("context", ("context_overflow", "context length", "context window", "compression_exhausted",
                 "maximum context", "too many tokens")),
    ("timeout", ("timed out", "timeout")),
    ("refused", ("content_policy", "refus")),
    ("empty", ("empty response", "returned nothing", "no response")),
)


def terminal_stop(result, *, loop_interrupt=False):
    if not isinstance(result, dict):
        return False
    statuses = {str(result.get(key) or "").strip().lower() for key in ("status", "state")}
    if result.get("cancelled") or result.get("canceled") or statuses.intersection({"cancelled", "canceled"}):
        return True
    return not loop_interrupt and (bool(result.get("interrupted")) or "interrupted" in statuses)


def classify_result(result) -> str | None:
    """Why a finished turn counts as the model struggling, or None.

    None for a turn that completed, and for one the person cancelled or
    interrupted — those are not the model failing.
    """
    if not isinstance(result, dict):
        return None
    status = str(result.get("status") or result.get("state") or "").strip().lower()
    if terminal_stop(result):
        return None
    unfinished = (
        result.get("completed") is False
        or bool(result.get("partial"))
        or bool(result.get("failed"))
        or bool(result.get("compression_exhausted"))
        or status in ("partial", "failed", "error", "compression_exhausted")
    )
    if not unfinished:
        return None
    text = " ".join(
        str(result.get(k) or "") for k in ("error", "reason", "status", "final_response")
    ).lower()
    if result.get("compression_exhausted"):
        return "context"
    for reason, needles in _REASONS:
        if any(n in text for n in needles):
            return reason
    if not str(result.get("final_response") or "").strip():
        return "empty"
    return "unfinished"


class LoopDetector:
    """A model calling the same tool with the same arguments again and again.

    The engine guards bad tool NAMES and bad JSON, not a well-formed call
    repeated forever — the commonest way a small local model stalls on a
    build. Trips when one call signature appears `threshold` times in the
    last `window` calls (so A,A,A and A,B,A,B,A both count).
    """

    def __init__(self, threshold: int = 3, window: int = 6):
        self.threshold = max(2, threshold)
        self.window = max(self.threshold, window)
        self._recent: list[str] = []

    @staticmethod
    def signature(name: str, args) -> str:
        try:
            canon = json.dumps(args, sort_keys=True, default=str) if not isinstance(args, str) else args
        except Exception:
            canon = str(args)
        return hashlib.sha256(f"{name}\0{canon}".encode()).hexdigest()

    def observe(self, name: str, args) -> bool:
        sig = self.signature(str(name or ""), args)
        self._recent.append(sig)
        self._recent = self._recent[-self.window:]
        return self._recent.count(sig) >= self.threshold

    def reset(self) -> None:
        self._recent.clear()


_REASON_WORDS = {
    "tool_errors": "kept making tool calls it couldn't run",
    "out_of_steps": "ran out of steps",
    "context": "ran out of room for the conversation",
    "timeout": "stopped answering",
    "refused": "refused the task",
    "empty": "stopped giving answers",
    "loop": "kept repeating the same step",
    "unfinished": "couldn't finish",
}


def takeover_message(rung_label: str, reason: str | None = None) -> str:
    """What the person reads in the turn when a paid rung takes over.

    Says three things: their computer's model did not finish, which of
    Amelia's models is taking over, and that it is paid ("at its price"),
    so a charge is never a surprise.
    """
    why = _REASON_WORDS.get(reason or "", _REASON_WORDS["unfinished"])
    return (
        f"Your computer's model couldn't finish this (it {why}); "
        f"{rung_label} is taking over at its price."
    )


def climb_message(from_label: str, to_label: str) -> str:
    return f"{from_label} couldn't finish this either; {to_label} is taking over at its price."


def continuation_prompt(reason: str | None = None) -> str:
    """The message a resumed turn starts with on the next rung."""
    why = _REASON_WORDS.get(reason or "", _REASON_WORDS["unfinished"])
    return (
        "[System: The previous model working on this task " + why + ". "
        "Continue the same task from where it stopped. Check what is already "
        "in the workspace before changing anything, do not redo finished "
        "steps, and finish the person's request.]"
    )


_RELAY_PATH = "/api/amelia/relay/"


def relay_base_url(local_origin: str, turn_key: str) -> str:
    """Where the engine sends a paid rung's calls: this server, on loopback,
    which forwards to Amelia's relay with the machine token and this turn's
    payer token. `turn_key` names the turn so the forwarder can find its
    payer; it is URL-encoded, never placed raw in a path."""
    return f"{local_origin.rstrip('/')}{_RELAY_PATH}{quote(str(turn_key), safe='')}/v1"


def fallback_entries(policy: TurnPolicy, local_origin: str, turn_key: str) -> list[dict]:
    """The rungs as engine fallback entries, cheapest first — empty unless
    this turn may escalate. The key is a placeholder: the real credential is
    added by the forwarder, never stored in Hermes' config."""
    if not policy.escalation_allowed:
        return []
    base = relay_base_url(local_origin, turn_key)
    return [
        {"provider": "custom", "model": rung_id, "base_url": base, "api_key": "amelia-relay"}
        for rung_id, _ in ladder(policy)
    ]


def rung_label(rung_id: str | None) -> str | None:
    return _RUNG_LABEL.get(str(rung_id or ""))
