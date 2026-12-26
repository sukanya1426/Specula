"""Offline workflow tests and optional real-TLC integration tests."""

import csv
import io
import json
import os
import shutil
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import checking
import run
from watch.history import history

MODEL = """---- MODULE base ----
EXTENDS Naturals, TLC
VARIABLE x
Init == x = 0
Next == x = 0 /\\ x' = 1
First == x = 0
Second == IF x = 1 THEN PrintT("SECOND_EVALUATED") ELSE TRUE
====
"""
CFG = "INIT Init\nNEXT Next\nINVARIANTS First Second\n"


class PipelineTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Path(tmp.name) / "case"
        self.out = Path(tmp.name) / "result"
        for p in ("old-source", "new-source", "spec"):
            (self.case / p).mkdir(parents=True)
        (self.case / "spec/base.tla").write_text("old")
        (self.case / "model-scope.md").write_text("scope")
        config = Path(tmp.name) / "editors.json"
        config.write_text(json.dumps({"model": [], "properties": [], "checks": {}}))
        self.opts = ["start", str(self.case), str(self.out), "--config", str(config), "--round3"]
        self.invocations = []
        self.parses = True
        self.tamper = ""
        self.empty = False
        self.third = "CHECKED"

    def fake(self, cmd, **kwargs):
        if cmd[0] != "codex":
            if "tla2sany.SANY" in cmd:
                print(f"Semantic processing of module {cmd[-1][:-4]}" if self.parses else "", file=kwargs["stdout"])
                return subprocess.CompletedProcess(cmd, 0)
            self.fail(f"Unexpected command: {cmd}")
        work = kwargs["cwd"]
        role = work.name
        self.invocations.append(role)
        message = "ok"
        if role == "model":
            (work / "spec/base.tla").write_text("new")
        elif role == "properties":
            (work / "spec/Update.tla").write_text("round 2")
        else:
            self.assertNotIn("resume", cmd)
            self.assertEqual((work / "spec/Update.tla").read_text(), "round 2")
            self.assertEqual((work / "old-spec/base.tla").read_text(), "old")
            self.assertFalse((work / "properties.md").exists())
            self.assertTrue((work / ".runs").is_dir())
            self.assertIn("same matching state", kwargs["input"])
            if self.tamper:
                (work / self.tamper).write_text("changed")
            if not self.empty:
                d = work / ".runs/001"
                shutil.copytree(work / "spec", d / "files")
                (d / "result.json").write_text(json.dumps(dict(timeout=False, violations={}, seconds=1.5)))
                (d / "coverage.json").write_text(
                    json.dumps(
                        dict(
                            requests={"s": {"predicate": "x=1", "properties": ["Second"]}},
                            scenarios={
                                "s": dict(
                                    status="EVALUATED",
                                    failed=[],
                                    joint=[1, 1],
                                    joint_false=[],
                                    missing=[],
                                    unreturned=[],
                                )
                            },
                            timed_out=False,
                            invalid=None,
                            results={"Second": {"true": [1, 1]}},
                        )
                    )
                )
            message = self.third
        for e in [
            {"type": "thread.started", "thread_id": role},
            {"type": "item.completed", "item": {"type": "agent_message", "text": message}},
            {"type": "turn.completed"},
        ]:
            print(json.dumps(e), file=kwargs["stdout"])

    @staticmethod
    def setup_tools(work, jar):
        (work / ".runs").mkdir()
        (work / "obligations.json").write_text('{"Update.cfg":{"invariants":["Second"]}}')
        return "stub"

    def run_case(self, argv):
        with (
            patch.dict(os.environ, TLA2TOOLS=str(self.case / "spec/base.tla"), CODEX_HOME=str(self.out.parent)),
            patch.object(run.subprocess, "run", side_effect=self.fake),
            patch.object(checking, "install", side_effect=self.setup_tools),
            patch.object(checking, "inventory"),
            redirect_stdout(io.StringIO()),
        ):
            return run.main(argv)

    def test_round3_fresh_sessions_and_repair(self):
        self.assertEqual(self.run_case(self.opts), 0)
        self.assertEqual(self.invocations, ["model", "properties", "checking-03"])
        self.assertEqual(self.run_case(["repair", str(self.out), "properties", "review again"]), 0)
        self.assertEqual(self.invocations[-2:], ["properties", "checking-05"])
        for n in ("03", "05"):
            self.assertTrue((self.out / f"checking-{n}/.runs/evidence.csv").exists())
        self.assertEqual((self.out / "checking-05/report.md").read_text().strip(), "CHECKED")

    def test_existing_run_can_be_checked_again(self):
        self.assertEqual(self.run_case(self.opts[:-1]), 0)
        self.assertEqual(self.run_case(["check", str(self.out)]), 0)
        self.third = "NEEDS_REVIEW\nLimited coverage"
        self.assertEqual(self.run_case(["check", str(self.out)]), 2)
        self.assertEqual(self.invocations[-2:], ["checking-03", "checking-04"])

    def test_unparsable_suite_needs_review(self):
        self.parses = False
        self.assertEqual(self.run_case(self.opts), 2)
        self.assertEqual(self.invocations, ["model", "properties", "checking-03"])

    def test_no_evidence_cannot_clear_review(self):
        self.empty = True
        self.assertEqual(self.run_case(self.opts), 2)

    def test_fixes_of_the_review_become_the_candidate(self):
        self.tamper = "spec/base.tla"
        self.run_case(self.opts)
        self.assertEqual((self.out / "properties/spec/base.tla").read_text(), "changed")
        self.assertIn("+changed", (self.out / "03-checking.diff").read_text())

    def test_protect_inputs(self):
        self.tamper = "old-spec/base.tla"
        with self.assertRaises(SystemExit):
            self.run_case(self.opts)
        self.assertEqual((self.out / "properties/spec/base.tla").read_text(), "new")


@unittest.skipUnless(os.environ.get("TLA2TOOLS"), "set TLA2TOOLS to run against TLC")
class TlcTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.template = cls.root / "template"
        spec = cls.template / "spec"
        spec.mkdir(parents=True)
        (cls.template / "work").mkdir()
        (spec / "base.tla").write_text(MODEL)
        (spec / "base.cfg").write_text(CFG)
        checking.install(cls.template, os.environ["TLA2TOOLS"])

    def setUp(self):
        self.w = self.root / self._testMethodName
        shutil.copytree(self.template, self.w)

    def call(
        self,
        inv="First Second",
        extra=(),
        rc=12,
        watch=True,
        body="both :: First,Second :: x=1\nabsent :: Second :: x=2\n",
    ):
        (self.w / "work/test.cfg").write_text(CFG.replace("First Second", inv))
        (self.w / "work/list").write_text(body)
        args = [
            "./tlc",
            *extra,
            *(["--watch", "work/list"] if watch else []),
            "-config",
            "work/test.cfg",
            "spec/base.tla",
        ]
        p = subprocess.run(args, cwd=self.w, capture_output=True, text=True, timeout=18)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        d = sorted(self.w.glob(".runs/[0-9]*"))[-1]
        return d, json.loads((d / "coverage.json").read_text()) if (d / "coverage.json").exists() else {}

    def test_true_false_and_early_stop_in_search_and_simulation(self):
        for opts in ([], ["-simulate", "num=3", "-depth", "5"]):
            for inv, expected in [
                ("First Second", "NO_JOINT_RESULT"),
                ("Second First", "EVALUATED"),
                ("First", "NOT_ACTIVE"),
            ]:
                plain, _ = self.call(inv, opts, watch=False)
                d, ev = self.call(inv, opts)
                self.assertEqual(
                    json.loads((plain / "trace.json").read_text())["counterexample"]["state"],
                    json.loads((d / "trace.json").read_text())["counterexample"]["state"],
                )
                both = ev["scenarios"]["both"]
                self.assertEqual(both["status"], expected)
                self.assertEqual(both.get("joint_false"), ["First"] if inv == "Second First" else None)
                self.assertEqual("SECOND_EVALUATED" in (d / "tlc.log").read_text(), inv == "Second First")
                self.assertEqual(ev["scenarios"]["absent"]["status"], "NOT_OBSERVED")
        result = checking.finalize(self.w, "CHECKED")
        self.assertIn("2/absent", result["missing"])
        self.assertEqual(result["failed"], ["1/both"])
        with open(self.w / ".runs/evidence.csv") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 12)
        self.assertEqual([x["false_at_joint"] for x in rows if x["status"] == "EVALUATED"], ["First", "First"])
        self.assertTrue(history(self.w / ".runs")["identical_states"])

    def test_unmonitored_and_missing_evidence(self):
        self.call(watch=False)
        self.assertEqual(set(checking.finalize(self.w, "CHECKED")["missing_invariants"]), {"First", "Second"})
        self.call(extra=["--audit"], watch=False)
        r = checking.finalize(self.w, "CHECKED")
        self.assertEqual(r["missing_invariants"], [])
        self.assertEqual(r["violations"], ["First"])

    def test_continue_and_timeout(self):
        _, ev = self.call(extra=["-continue"], rc=0)
        self.assertEqual(ev["scenarios"]["both"]["status"], "NO_JOINT_RESULT")
        _, ev = self.call(extra=["--seconds", "0.001"], rc=124)
        self.assertTrue(ev["timed_out"])
        self.assertEqual(ev["scenarios"]["both"]["status"], "UNVERIFIED")
        self.assertIn("First", checking.finalize(self.w, "CHECKED")["violations"])

    def test_long_runs_and_workers_are_allowed(self):
        self.call(extra=["--seconds", "900", "-workers", "2"], watch=False)
        self.call(extra=["--seconds", "900"])
        with self.assertRaises(AssertionError):
            self.call(extra=["-workers", "2"])
        self.assertNotIn("budget", (self.w / "tlc").read_text().lower())

    def test_invalid_monitor_and_no_false_merge(self):
        for expr in ("x = 2", "123", "x = 1"):
            self.call(body="same :: First :: " + expr + "\n", rc=12)
        data = history(self.w / ".runs")
        self.assertEqual(len(data["groups"]), 3)
        self.assertEqual({g["runs"][0]["status"] for g in data["groups"]}, {"EVALUATED", "UNVERIFIED", "NOT_OBSERVED"})

    def test_joint_success_is_not_an_unreported_failure(self):
        (self.w / "obligations.json").write_text('{"base.cfg":{"invariants":["Second"]}}')
        self.call(inv="Second", rc=0, body="ok :: Second :: x=1\n")
        result = checking.finalize(self.w, "CHECKED")
        self.assertEqual(result["review"], [])
        self.assertEqual(result["definitions"], 1)

    def test_ad_hoc_configuration_keeps_watched_violations(self):
        (self.w / "obligations.json").write_text("{}")
        self.call(inv="Second First")
        result = checking.finalize(self.w, "CHECKED")
        self.assertEqual(result["violations"], ["First"])
        self.assertIn("Property violations need review", result["review"])

    def test_control_cannot_cover_candidate(self):
        d, _ = self.call()
        (d / "files/base.tla").write_text("other input")
        r = checking.finalize(self.w, "CHECKED")
        self.assertEqual(set(r["missing_invariants"]), {"First", "Second"})
        self.assertIn("1/both", r["missing"])


if __name__ == "__main__":
    unittest.main()
