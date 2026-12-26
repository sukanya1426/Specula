"""Offline checks for the workflow runner."""

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import run


def suite_files(spec):
    return {p.name: p.read_text() for p in spec.iterdir()}


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.case = self.root / "case"
        self.out = self.root / "run"
        for name in ("old-source", "new-source", "spec"):
            (self.case / name).mkdir(parents=True)
        (self.case / "spec/base.tla").write_text("old")
        (self.case / "model-scope.md").write_text("scope")
        (self.case / "answer.md").write_text("held out")
        skills = json.loads((run.HERE / "separate-properties.json").read_text())
        names = {r: [str((run.HERE / x).resolve()) for x in skills[r]] for r in ("model", "actions", "properties")}
        self.config = self.root / "without-tlc.json"
        self.config.write_text(json.dumps({**names, "checks": {}}))
        self.editors = self.root / "editors.json"
        self.editors.write_text(json.dumps({"model": names["model"], "properties": names["properties"], "checks": {}}))
        self.start = ["start", str(self.case), str(self.out), "--config", str(self.editors)]
        self.calls = []
        self.report = "ready"
        self.revision = None
        self.session = None
        self.tested = "updated"
        self.real_run = subprocess.run
        env = patch.dict(os.environ, TLA2TOOLS="", CODEX_HOME=str(self.root / "codex"), HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        cli = patch.object(run.subprocess, "run", side_effect=self.invoke)
        cli.start()
        self.addCleanup(cli.stop)

    def invoke(self, cmd, **kwargs):
        if cmd[0] != "codex":
            self.assertEqual(cmd[0], sys.executable, "Only a configured check may really run")
            return self.real_run(cmd, **kwargs)
        work = kwargs["cwd"]
        role = work.name
        self.calls.append((role, cmd))
        self.assertFalse((work / "answer.md").exists())
        self.assertEqual((work / "old-spec/base.tla").read_text(), "old")
        if role == "model":
            (work / "spec/base.tla").write_text("updated")
        elif role.startswith("actions-"):
            self.assertFalse((work / "model.md").exists())
            self.assertEqual((work / "spec/base.tla").read_text(), "updated")
            (work / "new-source/probe_test.go").write_text("probe")
            (work / "spec/base.tla").write_text("tested")
        else:
            self.assertFalse((work / "model.md").exists())
            if "resume" not in cmd:
                self.assertEqual((work / "spec/base.tla").read_text(), self.tested)
            (work / "spec/Update.tla").write_text("predicate")
            if self.revision:
                (work / "spec/base.tla").write_text(self.revision)
                (work / "spec/MC.tla").write_text("wrapper")
        events = [
            {"type": "thread.started", "thread_id": self.session or role + "-id"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": self.report}},
            {"type": "turn.completed"},
        ]
        for event in events:
            print(json.dumps(event), file=kwargs["stdout"])

    def test_action_testing_hands_on_the_repaired_model(self):
        self.tested = "tested"
        self.assertEqual(run.main([*self.start, "--config", str(self.config)]), 0)
        self.assertEqual([role for role, _ in self.calls], ["model", "actions-02", "properties"])
        self.assertIn("spec-code-faithfulness", (self.out / "actions.prompt.md").read_text())
        self.assertIn("+tested", (self.out / "02-actions.diff").read_text())
        self.assertEqual((self.out / "model/spec/base.tla").read_text(), "updated")
        self.assertEqual((self.out / "properties/spec/base.tla").read_text(), "tested")
        self.assertFalse((self.out / "properties/new-source/probe_test.go").exists())

    def test_action_handoff_preserves_deletions_and_renames(self):
        (self.case / "spec/Helper.tla").write_text("helper")
        (self.case / "spec/Old.cfg").write_text("config")
        self.tested = "tested"

        def repair(cmd, **kwargs):
            work = kwargs["cwd"]
            spec = work / "spec"
            if work.name == "properties":
                self.assertEqual(suite_files(spec), {"base.tla": "tested", "helper.tla": "helper"})
            self.invoke(cmd, **kwargs)
            if work.name.startswith("actions-"):
                (spec / "Old.cfg").unlink()
                (spec / "Helper.tla").rename(spec / "helper.tla")

        with patch.object(run.subprocess, "run", side_effect=repair):
            self.assertEqual(run.main([*self.start, "--config", str(self.config)]), 0)
        self.assertEqual(self.calls[-1][0], "properties")
        self.assertEqual(
            suite_files(self.out / "model/spec"), {"base.tla": "updated", "Helper.tla": "helper", "Old.cfg": "config"}
        )

    def test_action_handoff_rejects_symlinks_and_miscased_base(self):
        (self.case / "spec/Helper.tla").write_text("helper")
        (self.case / "spec/Old.cfg").write_text("config")
        expected = {"base.tla": "updated", "Helper.tla": "helper", "Old.cfg": "config"}
        config = json.loads(self.config.read_text())
        del config["properties"]
        self.config.write_text(json.dumps(config))

        def replace(cmd, **kwargs):
            self.invoke(cmd, **kwargs)
            work = kwargs["cwd"]
            if work.name.startswith("actions-"):
                path = work / "spec" / name
                if name == "base.TLA":
                    (work / "spec/base.tla").rename(path)
                else:
                    path.unlink()
                    path.symlink_to(f"../old-spec/{name}")

        with patch.object(run.subprocess, "run", side_effect=replace):
            for index, name in enumerate((*expected, "base.TLA")):
                with self.subTest(name=name):
                    out = self.root / f"run-{index}"
                    with self.assertRaises(SystemExit):
                        run.main(["start", str(self.case), str(out), "--config", str(self.config)])
                    self.assertEqual(json.loads((out / "run.json").read_text())["status"], "failed")
                    self.assertEqual(suite_files(out / "model/spec"), expected)
                    self.assertEqual(suite_files(out / "properties/spec"), expected)

    def test_handoff_and_repair(self):
        self.assertEqual(run.main(self.start), 0)
        self.assertEqual([role for role, _ in self.calls], ["model", "properties"])
        self.assertTrue(all("resume" not in cmd for _, cmd in self.calls))
        self.assertIn("tla-update-scope", (self.out / "model.prompt.md").read_text())
        self.assertIn("name: action-notes", (self.out / "model.prompt.md").read_text())
        self.assertIn("name: property-update", (self.out / "properties.prompt.md").read_text())
        self.assertIn("+updated", (self.out / "01-model.diff").read_text())
        self.assertEqual(run.main(["repair", str(self.out), "properties", "check timing"]), 0)
        self.assertEqual(run.main(["repair", str(self.out), "model", "refine state"]), 0)
        self.assertEqual([cmd[-2] for _, cmd in self.calls[2:]], ["properties-id", "model-id", "properties-id"])
        self.assertEqual((self.case / "spec/base.tla").read_text(), "old")
        self.assertTrue((self.out / "previous-spec-04/Update.tla").exists())

    def test_custom_skill_and_failure_evidence(self):
        (self.root / "custom.md").write_text("my scope rules")
        check = [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(7)", "{spec}"]
        config = self.root / "experiment.json"
        config.write_text(json.dumps({"model": ["custom.md"], "properties": [], "checks": {"probe": check}}))
        self.assertEqual(run.main([*self.start, "--config", str(config)]), 2)
        self.assertIn("my scope rules", (self.out / "model.prompt.md").read_text())
        self.assertNotIn("name: property-update", (self.out / "properties.prompt.md").read_text())
        self.assertEqual((self.out / "checks-02/probe.log").read_text().strip(), str(self.out / "properties/spec"))
        self.assertEqual(json.loads((self.out / "run.json").read_text())["checks"], {"probe": "failed"})

    def test_property_step_may_change_any_module(self):
        self.revision = "refined"
        self.assertEqual(run.main(self.start), 0)
        self.assertEqual((self.out / "model/spec/base.tla").read_text(), "updated")
        self.assertEqual((self.out / "properties/spec/base.tla").read_text(), "refined")
        first = (self.out / "02-properties.diff").read_text()
        self.assertIn("-updated", first)
        self.assertIn("+refined", first)
        self.assertIn("b/spec/MC.tla", first)
        self.revision = "refined again"
        self.assertEqual(run.main(["repair", str(self.out), "properties", "check recovery"]), 0)
        self.assertEqual((self.out / "02-properties.diff").read_text(), first)
        self.assertIn("-refined", (self.out / "03-properties.diff").read_text())

    def test_builds_and_tlc_states_stay_in_their_step(self):
        def busy(cmd, **kwargs):
            self.invoke(cmd, **kwargs)
            work = kwargs["cwd"]
            (work / "new-source/target").mkdir()
            (work / "new-source/target/link").symlink_to("..")
            (work / "spec/states").mkdir()
            (work / "spec/base_TTrace_1.tla").write_text("trace")
            (work / "notes.txt").write_text("scratch")

        self.tested = "tested"
        with patch.object(run.subprocess, "run", side_effect=busy):
            self.assertEqual(run.main([*self.start, "--config", str(self.config)]), 0)
        self.assertNotIn("TTrace", (self.out / "02-actions.diff").read_text())
        self.assertNotIn("TTrace", (self.out / "03-properties.diff").read_text())

    def test_prompts_let_every_step_run_the_code_and_tlc(self):
        for role in ("model", "actions", "properties", "update", "bugs"):
            text = " ".join((run.HERE / f"{role}.md").read_text().split())
            self.assertIn("You may build and run the code", text)
            self.assertIn("SANY and TLC", text)

    def test_no_bans_that_only_an_experiment_needs(self):
        self.assertEqual(run.main(self.start), 0)
        self.assertTrue(all("--disable" not in cmd for _, cmd in self.calls))
        for role in (
            "model",
            "actions",
            "properties",
            "checking",
            "update",
            "review",
            "properties-and-checking",
            "bugs",
        ):
            self.assertNotRegex(
                (run.HERE / f"{role}.md").read_text(), "(?i)consult history|later\\s+versions|other agents|external"
            )

    def run_all(self, config, *extra):
        jar = self.root / "tla2tools.jar"
        jar.write_text("")
        with (
            patch.dict(os.environ, TLA2TOOLS=str(jar)),
            patch.object(run.checking, "install", return_value="stub"),
            patch.object(run.checking, "inventory"),
            patch.object(run.checking, "finalize", return_value={"review": []}),
            patch.object(run, "validate"),
        ):
            return run.main([*(extra or self.start[:3]), *(["--config", str(run.HERE / config)] if config else [])])

    def test_empty_skill_lists_do_not_request_origin_counts(self):
        config = self.root / "no-skills.json"
        config.write_text(json.dumps({"model": [], "checking": [], "bugs": [], "checks": {}}))
        with patch.dict(os.environ, TLA2TOOLS=str(self.case / "spec/base.tla")):
            run.prepare(self.case, self.out, config, None)
        for role in ("checking", "bugs"):
            prompt = (self.out / f"{role}.prompt.md").read_text()
            self.assertNotIn("four origins", prompt)
            self.assertNotIn("NEWLY_EXPOSED", prompt)

    def test_default_hunts_bugs_last_and_collects_all_reports(self):
        self.tested = "tested"
        self.report = "NO BUGS"
        self.assertEqual(self.run_all("default.json"), 0)
        self.assertEqual([role for role, _ in self.calls], ["model", "actions-02", "checking-03", "bugs-04"])
        known = (self.out / "bugs-04/known.md").read_text()
        self.assertEqual([x for x in known.splitlines() if x[:1] == "#"], ["# model", "# actions", "# checking"])
        bugs = (self.out / "bugs.prompt.md").read_text()
        self.assertIn("The list", bugs)
        self.assertEqual(bugs.count("name: bug-origin"), 1)
        self.assertIn("counts for all four origins", bugs)
        self.assertNotIn("preliminary", bugs.lower())
        for label in ("INTRODUCED", "NEWLY_EXPOSED", "PRE_EXISTING", "UNKNOWN"):
            self.assertIn(f"`{label}`", bugs)
        merged = (self.out / "checking.prompt.md").read_text()
        self.assertIn("Update the properties and check the model", merged)
        self.assertIn("name: property-update", merged)
        self.assertNotIn("NEWLY_EXPOSED", merged)
        self.report = (
            "BUGS\n\nINTRODUCED: 0 | NEWLY_EXPOSED: 0 | PRE_EXISTING: 1 | UNKNOWN: 0\n\n"
            "1. PRE_EXISTING: A retry applies an entry twice in both revisions."
        )
        self.assertEqual(self.run_all(None, "check", str(self.out)), 2)
        self.assertEqual([role for role, _ in self.calls][4:], ["checking-05", "bugs-06"])
        self.assertEqual((self.out / "bugs.md").read_text().strip(), self.report)
        self.assertNotIn("# bugs", (self.out / "bugs-06/known.md").read_text())

    def test_other_configs(self):
        self.tested = "tested"
        for name, steps in (
            ("three-steps.json", ["model", "actions-02", "checking-03"]),
            ("separate-properties.json", ["model", "actions-02", "properties", "checking-04"]),
        ):
            self.calls, self.out = [], self.root / name
            self.assertEqual(self.run_all(name, "start", str(self.case), str(self.out)), 0)
            self.assertEqual([role for role, _ in self.calls], steps)
            self.assertNotIn("NEWLY_EXPOSED", (self.out / "checking.prompt.md").read_text(), name)
        prompt = (self.root / "three-steps.json/model.prompt.md").read_text()
        self.assertIn("Update the model and its properties", prompt)
        self.assertIn("Question them with fresh eyes", (self.root / "three-steps.json/checking.prompt.md").read_text())

    def test_tlc_review_needs_the_jar(self):
        with patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
            run.main(self.start[:3])
        self.assertIn("TLA2TOOLS", err.getvalue())
        self.assertFalse(self.out.exists())

    def test_reject_scope_edit(self):
        def bad(cmd, **kwargs):
            self.invoke(cmd, **kwargs)
            if kwargs["cwd"].name == "properties":
                (kwargs["cwd"] / "model-scope.md").write_text("moved the goalposts")

        with (
            patch.object(run.subprocess, "run", side_effect=bad),
            self.assertRaisesRegex(SystemExit, "changed its inputs"),
        ):
            run.main(self.start)
        self.assertEqual(json.loads((self.out / "run.json").read_text())["status"], "failed")

    def test_reject_reused_session(self):
        self.session = "same"
        with self.assertRaisesRegex(SystemExit, "Unexpected session"):
            run.main(self.start)

    def adapt(self, cmd, **kwargs):
        """A stand-in for the Claude Code adapter that edits the workspace like the Codex stand-in."""
        if not cmd[0].endswith("/claude-code.sh"):
            return self.invoke(cmd, **kwargs)
        flags = dict(arg[2:].split("=", 1) for arg in cmd[1:])
        self.adapter_calls.append(flags)
        self.invoke(["codex"], cwd=kwargs["cwd"], stdout=io.StringIO())
        resume = Path(flags["resume-state"])
        if not resume.exists():
            resume.write_text(json.dumps({"session_id": kwargs["cwd"].name + "-id"}))
        Path(flags["log"].removesuffix(".log") + ".last-message.txt").write_text(self.report)

    def test_adapter_runs_every_turn_and_resumes_the_role_session(self):
        self.adapter_calls = []
        self.tested = "tested"
        start = [*self.start, "--config", str(self.config), "--agent", "claude-code", "--claude-alias", "wf"]
        with patch.object(run.subprocess, "run", side_effect=self.adapt):
            self.assertEqual(run.main(start), 0)
            self.assertEqual(run.main(["repair", str(self.out), "model", "refine state"]), 0)
            self.assertEqual(run.main(["repair", str(self.out), "properties", "check timing"]), 0)
        resumes = [Path(c["resume-state"]).name for c in self.adapter_calls]
        self.assertEqual(
            resumes,
            ["model.resume.json", "02-actions.resume.json", "properties.resume.json"]
            + ["model.resume.json", "05-actions.resume.json", "properties.resume.json"]
            + ["properties.resume.json"],
        )
        self.assertTrue(all(c["effort"] == "high" and c["claude-alias"] == "wf" for c in self.adapter_calls))
        self.assertIn("refine state", Path(self.adapter_calls[3]["prompt-file"]).read_text())
        state = json.loads((self.out / "run.json").read_text())
        self.assertEqual(state["sessions"]["model"], "model-id")
        self.assertEqual(state["agent"], "claude-code")

    def test_adapter_turns_keep_the_llm_and_account_of_the_start(self):
        work = {"CLAUDE_MODEL": "sonnet", "CLAUDE_ALIAS": "work"}
        other = {"CLAUDE_MODEL": "haiku", "CLAUDE_ALIAS": "other"}
        flags = ["--model", "opus", "--claude-alias", "wf"]
        for variable in work:
            os.environ.pop(variable, None)
        for name, extra, first, later, expected in (
            ("unset", [], work, {}, ("sonnet", "work")),
            ("changed", [], work, other, ("sonnet", "work")),
            ("added", [], {}, other, ("", "claude")),
            ("flags", flags, work, other, ("opus", "wf")),
        ):
            with self.subTest(name=name), patch.object(run.subprocess, "run", side_effect=self.adapt):
                self.adapter_calls, out = [], str(self.root / name)
                with patch.dict(os.environ, first):
                    start = ["start", str(self.case), out, *self.start[3:], "--agent", "claude-code", *extra]
                    self.assertEqual(run.main(start), 0)
                with patch.dict(os.environ, later):
                    self.assertEqual(run.main(["repair", out, "model", "refine state"]), 0)
                    self.assertEqual(self.run_all(None, "check", out), 0)
                used = [(call.get("model"), call.get("claude-alias")) for call in self.adapter_calls]
                self.assertEqual(used, [expected] * 5)

    def test_adapter_failure_fails_the_run(self):
        def fail(cmd, **kwargs):
            if not cmd[0].endswith("/claude-code.sh"):
                return self.invoke(cmd, **kwargs)
            raise subprocess.CalledProcessError(75, cmd)

        with patch.object(run.subprocess, "run", side_effect=fail), self.assertRaises(SystemExit):
            run.main([*self.start, "--agent", "claude-code"])
        self.assertEqual(json.loads((self.out / "run.json").read_text())["status"], "failed")

    def test_adapter_without_answer_fails_the_run(self):
        def silent(cmd, **kwargs):
            self.adapter_calls = []
            self.adapt(cmd, **kwargs)
            if cmd[0].endswith("/claude-code.sh"):
                Path(cmd[2].removeprefix("--log=").removesuffix(".log") + ".last-message.txt").unlink()

        with patch.object(run.subprocess, "run", side_effect=silent), self.assertRaisesRegex(SystemExit, "Incomplete"):
            run.main([*self.start, "--agent", "claude-code"])
        self.assertEqual(json.loads((self.out / "run.json").read_text())["status"], "failed")

    def test_codex_runs_without_agent(self):
        with patch.dict(os.environ, CLAUDE_MODEL="sonnet", CLAUDE_ALIAS="work"):
            self.assertEqual(run.main(self.start), 0)
        self.assertTrue(all(cmd[0] == "codex" and "--model" not in cmd for _, cmd in self.calls))
        self.assertNotIn("agent", json.loads((self.out / "run.json").read_text()))


if __name__ == "__main__":
    unittest.main()
