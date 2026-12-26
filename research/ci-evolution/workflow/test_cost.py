"""Offline checks for the time, tokens and cost of a run."""

import io
import json
import os
import shutil
import subprocess
import time
import unittest
from contextlib import redirect_stdout, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cost
import run

# Two requests of 200,000 tokens. Together they pass the size at which one request costs more.
LARGE = {"input_tokens": 200_000, "cached_input_tokens": 100_000, "output_tokens": 1000}
PRICES = {"input": 2.0, "cached": 0.2, "output": 10.0, "limit": 272_000}
SUCCESS = {"type": "result", "subtype": "success", "is_error": False}


def codex_tokens(count, tokens):
    return {key: count * tokens.get(key, 0) for key in (*cost.TOKENS, cost.CACHE_WRITES)}


def claude_model(usd, **extra):
    return {
        "inputTokens": 10,
        "outputTokens": 5,
        "cacheReadInputTokens": 100,
        "cacheCreationInputTokens": 20,
        "webSearchRequests": 0,
        "costUSD": usd,
        **extra,
    }


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.log = self.root / "turn.jsonl"
        table = {"as_of": "2026-12-01", "models": {"known": PRICES}}
        for patcher in (
            patch.dict(os.environ, CODEX_HOME=str(self.root / "codex"), HOME=str(self.root)),
            patch("specular.adapters.utils.pricing.load_prices", return_value=table),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.started = time.time()

    def write(self, *events):
        self.log.write_text("".join(json.dumps(event) + "\n" for event in events))

    def rollout(self, session, totals, root="main", model="known", age=0, requests=()):
        """The session file of Codex: one running total per request, and in new versions one record too."""
        when = datetime.fromtimestamp(self.started, timezone.utc) + timedelta(seconds=1 - age)
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        path = self.root / f"codex/sessions/2026/12/26/rollout-{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [] if path.exists() else [("session_meta", {"id": session, "session_id": root})]
        records.append(("turn_context", {"model": model}))
        records += [("token_usage_record", {"model": name, "usage": usage}) for name, usage in requests]
        records += [("event_msg", {"type": "token_count", "info": {"total_token_usage": total}}) for total in totals]
        with path.open("a") as stream:
            for kind, payload in records:
                print(json.dumps({"timestamp": stamp, "type": kind, "payload": payload}), file=stream)

    def codex(self, reported=None, model=None, session=None):
        done = [{"type": "turn.completed", "usage": {"reasoning_output_tokens": 0, **reported}}] if reported else []
        self.write({"type": "thread.started", "thread_id": "main"}, *done)
        return cost.codex_usage(self.log, model, session, self.started)

    def claude(self, result=None, session=None, saved=None, resume="model", **usage):
        for path in self.root.glob("*.json"):
            path.unlink()
        self.adapter(self.root, result, resume, **usage)
        return cost.claude_usage(self.root, {"agent": "claude-code"}, "01-model", session, saved)

    def adapter(self, folder, result=None, resume="model", turn="01-model", **usage):
        (folder / f"{resume}.resume.json").write_text('{"session_id": "main"}')
        (folder / f"{turn}.raw.json").write_text(json.dumps(result) if result else "{}\n{}\n")
        usage = usage or {"error": "parse_failed", "session_id": "main"}
        (folder / f"{turn}.usage.json").write_text(json.dumps(usage))

    def totals(self):
        return cost.claude_totals({}, "main")

    def saved(self, *costs, config=".claude"):
        path = self.root / config / "projects/work/main.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = ("APIDuration", "APIDurationWithoutRetries", "ToolDuration", "LinesAdded", "LinesRemoved", "Duration")
        with path.open("a") as stream:
            for usd in costs:
                record = {"type": "cost-state", "sessionId": "main", "totalCostUSD": usd, "startTime": 1}
                record |= {f"total{field}": 0 for field in fields} | {"modelUsage": {"m": claude_model(usd)}}
                print(json.dumps(record), file=stream)


class CostTest(Fixture):
    def test_codex_prices_each_request(self):
        self.rollout("main", [codex_tokens(1, LARGE), codex_tokens(1, LARGE), codex_tokens(2, LARGE)])
        usage = self.codex(codex_tokens(2, LARGE))
        self.assertAlmostEqual(usage.pop("cost_usd"), 2 * (0.2 + 0.02 + 0.01))
        self.assertEqual(
            usage,
            {"input_tokens": 400_000, "cached_input_tokens": 200_000, "output_tokens": 2000, "complete": True},
        )

    def test_codex_counts_only_the_new_part_of_a_resumed_session(self):
        self.rollout("main", [codex_tokens(1, LARGE)], age=60)
        self.rollout("main", [codex_tokens(2, LARGE)])
        usage = self.codex(codex_tokens(2, LARGE), session="main")
        self.assertEqual((usage["input_tokens"], usage["complete"]), (200_000, True))
        self.assertAlmostEqual(usage["cost_usd"], 0.23)

    def test_codex_counts_requests_that_compact_the_context(self):
        known = ("known", LARGE)
        self.rollout("main", [codex_tokens(1, LARGE)], age=60, requests=[known, known])
        self.rollout("main", [codex_tokens(2, LARGE)], requests=[known, known])
        self.rollout("child", [codex_tokens(1, LARGE)], requests=[known, known, known])
        usage = self.codex(codex_tokens(2, LARGE), session="main")
        self.assertEqual((usage["input_tokens"], usage["complete"]), (1_000_000, True))
        self.assertAlmostEqual(usage["cost_usd"], 5 * 0.23)

    def test_codex_prices_a_request_by_its_own_model(self):
        self.rollout("main", [codex_tokens(2, LARGE)], requests=[("known", LARGE), ("new", LARGE)])
        usage = self.codex(codex_tokens(2, LARGE))
        self.assertEqual((round(usage["cost_usd"], 6), usage["complete"]), (0.23, False))

    def test_codex_killed_before_it_saved_a_total(self):
        self.rollout("main", [], requests=[("known", LARGE)])
        usage = self.codex()
        self.assertEqual((round(usage["cost_usd"], 6), usage["complete"]), (0.23, False))

    def test_codex_adds_its_subagents_but_no_other_session(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        self.rollout("child", [codex_tokens(1, LARGE)])
        self.rollout("other", [codex_tokens(1, LARGE)], root="other")
        usage = self.codex(codex_tokens(1, LARGE))
        self.assertEqual((usage["input_tokens"], usage["complete"]), (400_000, True))

    def test_codex_prices_cache_writes(self):
        tokens = {"input_tokens": 100_000, "cached_input_tokens": 0, "output_tokens": 0}
        tokens[cost.CACHE_WRITES] = 40_000
        self.rollout("main", [tokens])
        self.assertAlmostEqual(self.codex(tokens)["cost_usd"], (60_000 * 2 + 40_000 * 2.5) / 1e6)

    def test_codex_keeps_the_cost_of_a_killed_turn(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        with (self.root / "codex/sessions/2026/12/26/rollout-main.jsonl").open("a") as stream:
            stream.write('{"timestamp": "20')
        usage = self.codex()
        self.assertEqual(usage["complete"], False)
        self.assertAlmostEqual(usage["cost_usd"], 0.23)

    def test_codex_marks_what_it_cannot_price(self):
        self.rollout("main", [codex_tokens(1, LARGE)], model="new")
        usage = self.codex(codex_tokens(1, LARGE))
        self.assertEqual((usage["cost_usd"], usage["complete"]), (None, False))
        self.rollout("child", [codex_tokens(1, {**LARGE, "input_tokens": 300_000})])
        self.rollout("priced", [codex_tokens(1, LARGE)])
        usage = self.codex(codex_tokens(1, LARGE))
        self.assertAlmostEqual(usage["cost_usd"], 0.23)
        self.assertFalse(usage["complete"])

    def test_codex_distrusts_a_session_file_that_disagrees(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        self.assertFalse(self.codex(codex_tokens(2, LARGE))["complete"])

    def test_codex_without_a_session_file(self):
        usage = self.codex(codex_tokens(1, LARGE), model="known")
        self.assertEqual((round(usage["cost_usd"], 6), usage["complete"]), (0.23, False))
        self.assertEqual(self.codex(codex_tokens(1, LARGE))["cost_usd"], None)
        self.assertEqual(self.codex(codex_tokens(2, LARGE), model="known", session="main"), {})
        self.assertEqual(self.codex(), {})

    def test_codex_continues_a_session_that_it_compressed(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        path = self.root / "codex/sessions/2026/12/26/rollout-main.jsonl"
        path.rename(f"{path}.zst")
        self.assertTrue(cost.session_saved({}, "main"))
        self.assertFalse(cost.session_saved({}, "other"))

    def test_claude_takes_the_usage_of_the_adapter(self):
        usage = self.claude(SUCCESS, total_cost_usd=0.5, model_usage={"m": claude_model(0.5, costBasis="list")})
        self.assertEqual(
            usage,
            {
                "input_tokens": 130,
                "cached_input_tokens": 100,
                "output_tokens": 5,
                "cost_usd": 0.5,
                "complete": True,
            },
        )

    def test_claude_marks_what_is_uncertain(self):
        known = {"total_cost_usd": 0.5, "model_usage": {"m": claude_model(0.5)}}
        guessed = {"total_cost_usd": 0.5, "model_usage": {"m": claude_model(0.5, costBasis="unknown")}}
        for result, usage, usd in (
            (SUCCESS, guessed, 0.5),
            ({**SUCCESS, "is_error": True}, known, 0.5),
            ({**SUCCESS, "subtype": "error_during_execution"}, known, 0.5),
            (SUCCESS, {"total_cost_usd": None, "model_usage": {}}, None),
        ):
            with self.subTest(result=result, usage=usage):
                usage = self.claude(result, **usage)
                self.assertEqual((usage["cost_usd"], usage["complete"]), (usd, False))

    def test_claude_recovers_the_cost_of_a_stopped_turn(self):
        self.assertEqual(self.claude(), {})
        self.saved(0.5)
        for resume in ("model", "01-model"):
            usage = self.claude(resume=resume)
            self.assertEqual((usage["cost_usd"], usage["input_tokens"], usage["complete"]), (0.5, 130, False))

    def test_claude_recovers_only_the_new_part_of_a_resumed_session(self):
        self.saved(0.5)
        saved = self.totals()
        self.assertEqual(self.claude(session="main", saved=saved), {})
        self.saved(0.75)
        self.assertEqual(self.claude(session="main", saved=saved)["cost_usd"], 0.25)
        self.assertEqual(self.claude(session="main"), {})
        usage = cost.claude_usage(self.root, {}, "03-actions", "main", saved)
        self.assertEqual((usage["cost_usd"], usage["complete"]), (0.25, False))

    def test_claude_without_any_file_of_the_adapter(self):
        self.saved(0.5)
        self.assertEqual(cost.claude_usage(self.root, {}, "01-model", None, None), {})

    def test_claude_reads_the_configuration_of_the_run(self):
        self.saved(0.5, config=".wf")
        self.assertIsNone(self.totals())
        self.assertEqual(cost.claude_totals({"claude_alias": "wf"}, "main")["total_cost_usd"], 0.5)

    def test_total(self):
        full, part = {"cost_usd": 1.5, "complete": True}, {"cost_usd": 0.25, "complete": False}
        unknown = {"cost_usd": None, "complete": False}
        for usage, expected, text in (
            ([full, full], {"usd": 3.0, "complete": True}, "Cost: $3.00"),
            ([full, part], {"usd": 1.75, "complete": False}, "Cost: $1.75 (incomplete)"),
            ([full, None], {"usd": 1.5, "complete": False}, "Cost: $1.50 (incomplete)"),
            ([unknown], {"usd": None, "complete": False}, "Cost: unknown"),
        ):
            state = {"turns": [str(i) for i in range(len(usage))]}
            state["usage"] = {str(i): entry for i, entry in enumerate(usage) if entry}
            self.assertEqual(cost.total(state), expected)
            self.assertEqual(cost.describe(expected), text)


class RunnerTest(Fixture):
    def setUp(self):
        super().setUp()
        case = self.root / "case"
        for name in ("old-source", "new-source", "spec"):
            (case / name).mkdir(parents=True)
        (case / "spec/base.tla").write_text("old")
        (case / "model-scope.md").write_text("scope")
        config = self.root / "config"
        config.write_text(json.dumps({"model": [], "checks": {}}))
        self.out = self.root / "run"
        self.start = ["start", str(case), str(self.out), "--config", str(config), "--agent", "claude-code"]
        self.usd = 0.5
        self.failure = None
        for patcher in (
            patch.object(run.subprocess, "run", side_effect=self.fake),
            patch.dict(os.environ, TLA2TOOLS="", CLAUDE_MODEL="", CLAUDE_ALIAS=""),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake(self, command, **kwargs):
        self.assertTrue(command[0].endswith("/claude-code.sh"), f"Unexpected command: {command}")
        state = json.loads((self.out / "run.json").read_text())
        self.assertFalse(state["cost"]["complete"])
        self.assertAlmostEqual(state["usage"][state["turns"][-1]]["started"], time.time(), delta=60)
        turn = state["turns"][-1]
        self.saved(self.usd)
        if self.failure:
            self.adapter(self.out, turn=turn)
            raise self.failure
        self.adapter(self.out, SUCCESS, turn=turn, total_cost_usd=0.5, model_usage={"m": claude_model(0.5)})
        (self.out / f"{turn}.last-message.txt").write_text("ok")

    def main(self, *argv):
        with redirect_stdout(io.StringIO()) as output:
            code = run.main(list(argv))
        return code, output.getvalue(), json.loads((self.out / "run.json").read_text())

    def test_run_and_repair(self):
        code, output, state = self.main(*self.start)
        self.assertEqual((code, state["cost"]), (0, {"usd": 0.5, "complete": True}))
        self.assertIn("Cost: $0.50\n", output)
        _, output, state = self.main("repair", str(self.out), "model", "again")
        self.assertEqual([entry["cost_usd"] for entry in state["usage"].values()], [0.5, 0.5])
        self.assertEqual((state["turns"], list(state["usage"])), (["01-model", "02-model"],) * 2)
        self.assertIn("Cost: $1.00\n", output)

    def test_run_with_codex(self):
        def codex(command, stdout, **kwargs):
            self.rollout("main", [codex_tokens(1, LARGE)])
            for event in (
                {"type": "thread.started", "thread_id": "main"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
                {"type": "turn.completed", "usage": {"reasoning_output_tokens": 0, **codex_tokens(1, LARGE)}},
            ):
                print(json.dumps(event), file=stdout)

        with patch.object(run.subprocess, "run", side_effect=codex):
            code, output, state = self.main(*self.start[:-2])
        self.assertEqual((code, state["usage"]["01-model"]["input_tokens"]), (0, 200_000))
        self.assertEqual((round(state["cost"]["usd"], 6), state["cost"]["complete"]), (0.23, True))
        self.assertIn("Cost: $0.23\n", output)

    def test_a_failed_codex_turn_gives_the_reason(self):
        blocked = {"type": "turn.failed", "error": {"message": "Blocked by the safety filter."}}
        for event, expected in (
            (blocked, "^01-model failed: Blocked by the safety filter. "),
            ({"type": "turn.failed"}, "exit status 1"),
            ({"type": "turn.started"}, "exit status 1"),
        ):

            def codex(command, stdout, event=event, **kwargs):
                print(json.dumps(event), file=stdout, flush=True)
                raise subprocess.CalledProcessError(1, command)

            with self.subTest(event=event), patch.object(run.subprocess, "run", side_effect=codex):
                with self.assertRaisesRegex(SystemExit, expected):
                    self.main(*self.start[:-2])
                state = json.loads((self.out / "run.json").read_text())
                self.assertEqual((state["status"], state["cost"]["complete"]), ("failed", False))
            shutil.rmtree(self.out)

    def test_a_stopped_repair_adds_only_its_own_cost(self):
        self.main(*self.start)
        self.usd, self.failure = 0.75, subprocess.CalledProcessError(143, "claude-code.sh")
        with self.assertRaises(SystemExit):
            self.main("repair", str(self.out), "model", "again")
        state = json.loads((self.out / "run.json").read_text())
        self.assertEqual((state["status"], state["cost"]), ("failed", {"usd": 0.75, "complete": False}))

    def test_failed_turns_keep_their_cost(self):
        for failure, status in (
            (subprocess.CalledProcessError(1, "claude-code.sh"), "failed"),
            (KeyboardInterrupt(), "interrupted"),
        ):
            with self.subTest(status=status), redirect_stdout(io.StringIO()) as output:
                self.failure, self.out = failure, self.root / f"run-{status}"
                self.start[2] = str(self.out)
                with suppress(SystemExit):
                    run.main(self.start)
                state = json.loads((self.out / "run.json").read_text())
                self.assertEqual((state["status"], state["cost"]), (status, {"usd": 0.5, "complete": False}))
                self.assertIn("Cost: $0.50 (incomplete)", output.getvalue())

    def test_resume_keeps_the_cost_of_the_interrupted_turn(self):
        with patch.object(cost, "finish", side_effect=KeyboardInterrupt):
            self.main(*self.start)
        _, output, state = self.main("resume", str(self.out))
        self.assertEqual([entry["cost_usd"] for entry in state["usage"].values()], [0.5, 0.5])
        self.assertIsNone(state["usage"]["01-model"]["seconds"])
        self.assertIn("Cost: $1.00\n", output)
        self.failure = KeyboardInterrupt()
        self.main("repair", str(self.out), "model", "again")
        self.failure = None
        _, _, state = self.main("resume", str(self.out))
        self.assertIsNotNone(state["usage"]["03-model"]["seconds"])

    def test_an_accounting_error_does_not_lose_the_turn(self):
        with patch.object(cost, "claude_usage", side_effect=KeyError("tokens")):
            code, output, state = self.main(*self.start)
        self.assertEqual((code, state["status"], state["cost"]), (0, "completed", {"usd": None, "complete": False}))
        self.assertIn("cost unknown", output)

    def test_runs_from_before_the_cost_was_recorded(self):
        self.main(*self.start)
        state = json.loads((self.out / "run.json").read_text())
        del state["usage"], state["cost"]
        (self.out / "run.json").write_text(json.dumps(state))
        _, _, state = self.main("repair", str(self.out), "model", "again")
        self.assertEqual(state["cost"], {"usd": 0.5, "complete": False})


if __name__ == "__main__":
    unittest.main()
