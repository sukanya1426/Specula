"""Record the time, tokens and estimated cost of each turn and of the whole run."""

import json
import math
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from specular.adapters.utils.claude_usage import invocation_usage, restored_totals  # noqa: E402
from specular.adapters.utils.codex_usage import counters  # noqa: E402
from specular.adapters.utils.pricing import estimate  # noqa: E402

TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
CACHE_WRITES = "cache_write_input_tokens"


def begin(state, turn, session):
    """Note what is needed to find the cost of the turn, even if the runner is killed."""
    saved = claude_totals(state, session) if state.get("agent") else None
    state.setdefault("usage", {})[turn] = {"started": time.time(), "saved": saved}


@contextmanager
def record(run, state, turn, session):
    """Keep the time, tokens and cost of a turn in the state, also when the turn fails."""
    clock = time.monotonic()
    try:
        yield
    finally:
        finish(run, state, turn, session, round(time.monotonic() - clock, 1))


def recover(run, state, turn, session):
    """Find the cost of a turn whose runner was killed. Its time stays unknown."""
    if "started" in state["usage"][turn]:
        finish(run, state, turn, session, None)


def finish(run, state, turn, session, seconds):
    begun = state["usage"][turn]
    entry = {"seconds": seconds, "cost_usd": None, "complete": False}
    try:
        if state.get("agent"):
            entry.update(claude_usage(run, state, turn, session, begun["saved"]))
        else:
            entry.update(codex_usage(run / f"{turn}.jsonl", state["model"], session, begun["started"]))
    except Exception as error:  # A missing cost must not lose the work of the turn.
        print(f"{turn}: cost unknown ({error!r})", flush=True)
    state["usage"][turn] = entry
    state["cost"] = total(state)


def total(state):
    turns = [state.get("usage", {}).get(turn) or {} for turn in state["turns"]]
    costs = [turn["cost_usd"] for turn in turns if turn.get("cost_usd") is not None]
    return {"usd": math.fsum(costs) if costs else None, "complete": all(turn.get("complete") for turn in turns)}


def describe(cost):
    if cost["usd"] is None:
        return "Cost: unknown"
    return f"Cost: ${cost['usd']:.2f}" + ("" if cost["complete"] else " (incomplete)")


def events(log):
    """Skip broken lines: a killed CLI can leave a cut last line."""
    with log.open(errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event


def codex_usage(log, model, session, started):
    """Price each request that Codex saved since the start, including those of its subagents.

    The log only has the running total of the main thread. That is too little for prices that
    depend on the size of a request, and it leaves out subagents and turns that were killed.
    Like token_count, it also leaves out requests that compact the context. Only the
    token_usage_record entries have them, but older versions of Codex do not write those.
    """
    sid, reported = None, {}
    for event in events(log):
        if event.get("type") == "thread.started":
            sid = event["thread_id"]
        elif event.get("type") == "turn.completed":
            reported = counters(event)
    since = datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    requests, saved = [], None
    for path in codex_sessions().rglob("rollout-*.jsonl") if sid else ():
        if path.stat().st_mtime < started - 2:
            continue
        records = events(path)
        meta = next(records, {}).get("payload") or {}
        if sid not in (meta.get("session_id"), meta.get("id")):
            continue
        name, last, recorded, counted = None, {}, [], []
        for entry in records:
            payload = entry.get("payload") or {}
            if entry.get("type") == "turn_context":
                name = payload.get("model")
            elif entry.get("type") == "token_usage_record":
                if entry["timestamp"] >= since:
                    recorded.append((payload.get("model") or name or "", payload["usage"]))
            elif payload.get("type") == "token_count" and payload.get("info"):
                now = payload["info"]["total_token_usage"]
                added = {key: now.get(key, 0) - last.get(key, 0) for key in (*TOKENS, CACHE_WRITES)}
                last = now
                if entry["timestamp"] >= since and any(added.values()):
                    counted.append((name or "", added))
        requests += recorded or counted
        if meta.get("id") == sid:
            saved = last
    if saved is None:
        # Without the session file, the reported total is this turn only if the session is new.
        if not reported or session:
            return {}
        requests = [(model or "", reported)]
    known = bool(saved and reported) and all(saved.get(key) == reported.get(key) for key in TOKENS)
    costs = [price(name, tokens) for name, tokens in requests]
    priced = [cost for cost in costs if cost is not None]
    return {
        **{key: sum(tokens.get(key, 0) for _, tokens in requests) for key in TOKENS},
        "cost_usd": math.fsum(priced) if priced else None,
        "complete": known and len(priced) == len(costs) > 0,
    }


def price(model, tokens):
    """A cache write costs 1.25 times the input price by default."""
    cost, _ = estimate(model, {key: tokens.get(key, 0) for key in TOKENS})
    if cost is not None and (writes := tokens.get(CACHE_WRITES)):
        cost += 0.25 * estimate(model, {"input_tokens": writes, "cached_input_tokens": 0, "output_tokens": 0})[0]
    return cost


def claude_usage(run, state, turn, session, saved):
    """Take the usage that the adapter wrote for this turn.

    A stopped turn has none. Claude Code still saves the totals of the session, unless it is killed.
    """
    usage = load(run / f"{turn}.usage.json")
    if "model_usage" not in usage:
        role = turn.split("-", 1)[1]
        resume = load(run / f"{turn}.resume.json") or load(run / f"{role}.resume.json")
        after = claude_totals(state, session or resume.get("session_id"))
        before = saved if session else {"total_cost_usd": 0, "model_usage": {}}
        if not after:
            return {}
        final = {"total_cost_usd": after["total_cost_usd"], "modelUsage": after["model_usage"]}
        usage = invocation_usage([final], resumed=True, restored=before)
        if not usage["total_cost_usd"]:
            return {}
    models = usage["model_usage"].values()
    cached = sum(entry.get("cacheReadInputTokens", 0) for entry in models)
    fresh = sum(entry.get("inputTokens", 0) + entry.get("cacheCreationInputTokens", 0) for entry in models)
    result = load(run / f"{turn}.raw.json")
    completed = result.get("subtype") == "success" and not result.get("is_error")
    # Claude Code guesses the price of a model that is newer than the CLI.
    guessed = any(entry.get("costBasis") == "unknown" for entry in models)
    return {
        "input_tokens": fresh + cached,
        "cached_input_tokens": cached,
        "output_tokens": sum(entry.get("outputTokens", 0) for entry in models),
        "cost_usd": usage["total_cost_usd"],
        "complete": completed and usage["total_cost_usd"] is not None and not guessed,
    }


def codex_sessions():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def session_saved(state, session):
    """Whether the agent can continue the session. One that was killed at its start is not saved.

    Codex compresses old session files to .jsonl.zst and still continues them.
    """
    if state.get("agent"):
        return claude_totals(state, session) is not None
    return any(codex_sessions().rglob(f"rollout-*{session}.jsonl*"))


def claude_totals(state, session):
    return restored_totals(Path.home() / f".{state.get('claude_alias') or 'claude'}", session or "")


def load(path):
    try:
        value = json.loads(path.read_text(errors="replace"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
