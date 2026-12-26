"""Offline checks for the cost limit of a run."""

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cost
import run
from test_cost import LARGE, SUCCESS, Fixture, claude_model

# Stands in for the Codex CLI. Each request costs $0.23.
CODEX = """
import json, os, pathlib, signal, sys, time
from datetime import datetime, timezone

root = pathlib.Path(os.environ["CODEX_HOME"])
plan = json.loads((root / "plan.json").read_text())
turn = plan.pop(0) if plan else {}
(root / "plan.json").write_text(json.dumps(plan))
if turn.get("stubborn"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(turn.get("wait", 0))
prompt = sys.stdin.read()
resumed = "resume" in sys.argv
with (root / "calls").open("a") as stream:
    print(json.dumps({"pid": os.getpid(), "resumed": resumed, "prompt": len(prompt)}), file=stream)
sid = sys.argv[-2] if resumed else f"session-{os.getpid()}"
print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
path = root / f"sessions/rollout-1-{sid}.jsonl"
path.parent.mkdir(exist_ok=True)
count = path.read_text().count("token_count") if resumed else 0


def usage():
    return {key: count * value for key, value in json.loads(os.environ["REQUEST"]).items()}


with path.open("a") as stream:

    def write(kind, payload):
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        print(json.dumps({"timestamp": stamp, "type": kind, "payload": payload}), file=stream, flush=True)

    if not resumed:
        write("session_meta", {"id": sid, "session_id": sid})
    write("turn_context", {"model": turn.get("model", "known")})
    for _ in range(turn.get("requests", 1)):
        count += 1
        write("event_msg", {"type": "token_count", "info": {"total_token_usage": usage()}})
time.sleep(turn.get("hang", 0))
if turn.get("fail"):
    sys.exit(1)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "NO BUGS"}}))
print(json.dumps({"type": "turn.completed", "usage": {"reasoning_output_tokens": 0, **usage()}}))
"""


class LimitTest(Fixture):
    def setUp(self):
        super().setUp()
        case = self.root / "case"
        for name in ("old-source", "new-source", "spec"):
            (case / name).mkdir(parents=True)
        (case / "spec/base.tla").write_text("old")
        (case / "model-scope.md").write_text("scope")
        self.config = self.root / "config"
        self.config.write_text(json.dumps({"model": [], "bugs": [], "checks": {}}))
        self.out = self.root / "run"
        self.start = ["start", str(case), str(self.out), "--config", str(self.config)]
        for patcher in (patch.dict(os.environ, TLA2TOOLS=""), patch.object(run, "POLL_SECONDS", 0.1)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, *argv):
        with redirect_stdout(io.StringIO()) as output:
            code = run.main([str(arg) for arg in argv])
        return code, output.getvalue(), self.state()

    def state(self):
        return json.loads((self.out / "run.json").read_text())

    def refuse(self, message, *argv):
        with redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit) as stop:
            run.main([str(arg) for arg in argv])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn(message, output.getvalue())


class ClaudeLimitTest(LimitTest):
    def setUp(self):
        super().setUp()
        self.start += ["--agent", "claude-code"]
        self.failure = None
        self.turns = []
        patcher = patch.object(run.subprocess, "run", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake(self, command, **kwargs):
        """Each turn costs $0.50."""
        flags = dict(arg[2:].split("=", 1) for arg in command[1:])
        self.assertNotIn("max-budget", flags)
        turn = self.state()["turns"][-1]
        self.turns.append(turn)
        resume = Path(flags["resume-state"])
        sid = cost.load(resume).get("session_id") or f"session-{turn}"
        usage = {"total_cost_usd": 0.5, "model_usage": {"m": claude_model(0.5)}}
        self.adapter(self.out, self.failure or SUCCESS, resume.name.split(".")[0], turn, **usage)
        resume.write_text(json.dumps({"session_id": sid}))
        if self.failure:
            raise subprocess.CalledProcessError(1, command)
        (self.out / f"{turn}.last-message.txt").write_text("NO BUGS")

    def test_stop_before_the_next_step_and_continue_with_a_higher_limit(self):
        code, output, state = self.main(*self.start, "--cost-limit", 0.3)
        self.assertEqual((code, state["status"], state["todo"]), (3, "incomplete", ["bugs", "validate"]))
        self.assertEqual(state["cost"], {"usd": 0.5, "complete": True})
        self.assertIn("reached its cost limit of $0.30. Raise it with --cost-limit", output)
        for limit in ([], ["--cost-limit", 0.4], ["--cost-limit", 0.5]):
            code, _, state = self.main("resume", self.out, *limit)
            self.assertEqual((code, state["status"], self.turns), (3, "incomplete", ["01-model"]))
        code, _, state = self.main("resume", self.out, "--cost-limit", 0.6)
        self.assertEqual((code, state["status"], self.turns), (0, "completed", ["01-model", "02-bugs"]))

    def test_remove_the_limit(self):
        self.main(*self.start, "--cost-limit", 0.5)
        code, _, state = self.main("resume", self.out, "--cost-limit", "none")
        self.assertEqual((code, state["status"], state["cost_limit_usd"]), (0, "completed", None))

    def test_check_and_repair_of_a_finished_run(self):
        code, _, state = self.main(*self.start, "--cost-limit", 1)
        self.assertEqual((code, state["status"], state["cost"]["usd"]), (0, "completed", 1.0))
        before = (self.out / "run.json").read_text()
        self.refuse("reached its cost limit of $1.00", "check", self.out)
        self.refuse("reached its cost limit of $0.90", "repair", self.out, "model", "again", "--cost-limit", 0.9)
        self.assertEqual((self.out / "run.json").read_text(), before)
        code, _, state = self.main("repair", self.out, "model", "again", "--cost-limit", 1.5)
        self.assertEqual((code, state["status"], state["todo"]), (3, "incomplete", ["bugs", "validate"]))

    def test_a_finished_turn_is_used_even_at_the_limit(self):
        actual = run.copy_suite

        def stop(src, dst):
            if dst == self.out / "properties/spec":
                raise KeyboardInterrupt
            actual(src, dst)

        with patch.object(run, "copy_suite", stop), self.assertRaises(KeyboardInterrupt):
            self.main(*self.start, "--cost-limit", 0.5)
        self.assertTrue(self.state()["step"]["done"])
        code, _, state = self.main("resume", self.out)
        self.assertEqual((code, state["todo"], len(self.turns)), (3, ["bugs", "validate"], 1))

    def test_other_failures_stay_failures(self):
        self.failure = {"type": "result", "subtype": "error_during_execution", "is_error": True}
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()):
            run.main([*self.start, "--cost-limit", "5"])
        self.assertEqual(self.state()["status"], "failed")

    def test_unknown_cost(self):
        with patch.object(cost, "claude_usage", side_effect=KeyError("tokens")):
            code, output, state = self.main(*self.start, "--cost-limit", 5)
        self.assertEqual((code, state["status"], len(state["turns"])), (3, "incomplete", 1))
        self.assertIn("Remove it with --cost-limit none", output)
        code, _, state = self.main("resume", self.out, "--cost-limit", "none")
        self.assertEqual((code, state["status"]), (0, "completed"))

    def test_invalid_limits(self):
        for limit in ("0", "-1", "0.001", "nan", "inf", "", "$5", "None"):
            with self.subTest(limit=limit):
                self.refuse("--cost-limit", *self.start, f"--cost-limit={limit}")
        self.assertFalse(self.out.exists())


class CodexLimitTest(LimitTest):
    def setUp(self):
        super().setUp()
        self.home = self.root / "codex"
        (self.root / "bin").mkdir()
        self.home.mkdir()
        codex = self.root / "bin/codex"
        codex.write_text(f"#!{sys.executable}\n{CODEX}")
        codex.chmod(0o755)
        path = f"{codex.parent}{os.pathsep}{os.environ['PATH']}"
        patcher = patch.dict(os.environ, PATH=path, REQUEST=json.dumps(LARGE))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plan()

    def plan(self, *turns):
        (self.home / "plan.json").write_text(json.dumps(turns))

    def calls(self):
        return [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]

    def check_stopped(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_stop_in_a_turn_and_continue_with_a_higher_limit(self):
        self.plan({}, {"requests": 3, "hang": 60})
        code, output, state = self.main(*self.start, "--cost-limit", 0.8)
        self.assertEqual((code, state["status"], state["todo"]), (3, "incomplete", ["bugs", "validate"]))
        self.assertEqual((round(state["cost"]["usd"], 6), state["cost"]["complete"]), (0.92, False))
        self.assertIn("reached its cost limit of $0.80", output)
        self.assertLess(state["usage"]["02-bugs"]["seconds"], 8)
        self.check_stopped(self.calls()[1]["pid"])
        self.assertEqual(self.main("resume", self.out)[0], 3)
        self.plan({"requests": 2, "hang": 0.5})
        code, _, state = self.main("resume", self.out, "--cost-limit", 2)
        self.assertEqual((code, round(state["cost"]["usd"], 6)), (0, 1.38))
        self.assertEqual([call["resumed"] for call in self.calls()], [False, False, True])

    def test_a_slow_start_gets_the_whole_prompt(self):
        prompt = "word " * 100_000
        (self.root / "skill.md").write_text(prompt)
        self.config.write_text(json.dumps({"model": ["skill.md"], "checks": {}}))
        self.plan({"wait": 0.5})
        self.assertEqual(self.main(*self.start, "--cost-limit", 5)[0], 0)
        self.assertGreater(self.calls()[0]["prompt"], len(prompt))

    def test_a_codex_that_does_not_stop_is_killed(self):
        self.plan({"requests": 5, "hang": 60, "stubborn": True})
        actual = subprocess.Popen.wait
        with patch.object(subprocess.Popen, "wait", lambda self, timeout=None: actual(self, timeout and 0.1)):
            code, _, _ = self.main(*self.start, "--cost-limit", 1)
        self.assertEqual(code, 3)
        self.check_stopped(self.calls()[0]["pid"])

    def test_unknown_price(self):
        self.plan({"model": "new", "hang": 60})
        code, output, state = self.main(*self.start, "--cost-limit", 5)
        self.assertEqual((code, state["status"]), (3, "incomplete"))
        self.assertIn("Remove it with --cost-limit none", output)
        self.plan({"model": "new"})
        code, _, state = self.main("resume", self.out, "--cost-limit", "none")
        self.assertEqual((code, state["status"]), (0, "completed"))
        self.refuse("price of a turn is unknown", "repair", self.out, "model", "again", "--cost-limit", 5)

    def test_a_failed_read_is_repeated(self):
        actual, results = cost.codex_usage, [OSError()]

        def read(*args):
            if results:
                raise results.pop()
            return actual(*args)

        self.plan({"requests": 5, "hang": 60})
        with patch.object(cost, "codex_usage", read):
            code, output, _ = self.main(*self.start, "--cost-limit", 1)
        self.assertEqual((code, results), (3, []))
        self.assertIn("reached its cost limit", output)

    def test_failures_and_interruptions(self):
        self.plan({"fail": True})
        with self.assertRaisesRegex(SystemExit, "exit status 1"), redirect_stdout(io.StringIO()):
            run.main([*self.start, "--cost-limit", "5"])
        self.assertEqual(self.state()["status"], "failed")
        self.plan({"hang": 60})
        with patch.object(cost, "watch", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.main("resume", self.out)
        self.check_stopped(self.calls()[1]["pid"])
        self.assertEqual(self.main("resume", self.out)[2]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
