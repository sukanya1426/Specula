"""Offline checks for resuming an interrupted run."""

import fcntl
import io
import json
import os
import runpy
import shlex
import shutil
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import run

ORDER = ["model", "actions", "properties", "checking", "bugs"]
REPORT = {"checking": "CHECKED", "bugs": "NO BUGS"}


class ResumeTest(unittest.TestCase):
    agent = None

    def setUp(self):
        self.output = io.StringIO()
        output = redirect_stdout(self.output)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.out = self.root / "run"
        case = self.root / "case"
        for name in ("old-source", "new-source", "spec"):
            (case / name).mkdir(parents=True)
        (case / "new-source/code.go").write_text("code")
        (case / "spec/base.tla").write_text("old\n")
        (case / "spec/Old.cfg").write_text("config")
        (case / "model-scope.md").write_text("scope")
        jar = self.root / "tla2tools.jar"
        jar.write_text("")
        config = self.root / "config.json"
        config.write_text(json.dumps({**{role: [] for role in ORDER}, "checks": {"probe": ["true"]}}))
        self.start = ["start", str(case), str(self.out), "--config", str(config)]
        if self.agent:
            self.start += ["--agent", self.agent]
        self.turns = []
        self.sessions = 0
        self.stop = {}
        self.on_call = lambda: None
        self.actual = subprocess.run
        home = {"CODEX_HOME": str(self.root / "codex"), "HOME": str(self.root)}
        for patcher in (
            patch.dict(os.environ, TLA2TOOLS=str(jar), CLAUDE_MODEL="", CLAUDE_ALIAS="", **home),
            patch.object(run.subprocess, "run", side_effect=self.fake),
            patch.object(run.checking, "install", side_effect=self.install),
            patch.object(run.checking, "inventory"),
            patch.object(run.checking, "finalize", return_value={"review": []}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def install(self, work, jar):
        (work / "tools").mkdir()
        (work / "tools/tool").write_text("tool")
        return "stub"

    def fake(self, command, **kwargs):
        """Append a line to the model. A stop is raised after the edit and before the report."""
        if command[0] == "java":
            kwargs["stdout"].write(f"Semantic processing of module {command[-1][:-4]}\n")
            return subprocess.CompletedProcess(command, 0)
        if command[0] != "codex" and not command[0].endswith("/claude-code.sh"):
            self.assertEqual(command, ["true"], "Only the configured check may really run")
            return self.actual(command, **kwargs)
        self.on_call()
        work = kwargs["cwd"]
        role = work.name.split("-")[0]
        prompt, sid = self.claude_input(command) if self.agent else self.codex_input(command, kwargs)
        self.turns.append((role, "resume" if sid else "start", prompt))
        sid = self.open_session(command, kwargs, sid)
        base = work / "spec/base.tla"
        base.write_text((base.read_text() + role + "\n").replace(f"{role}\n{role}\n", f"{role}\n"))
        (work / "spec/Old.cfg").unlink(missing_ok=True)
        if stop := self.stop.pop(role, None):
            stop(work)
        self.answer(command, kwargs, REPORT.get(role, f"{role} done"))

    def save_session(self, path, command, known):
        """Both agents refuse to continue a session that they did not save."""
        if known and not path.exists():
            raise subprocess.CalledProcessError(1, command)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def codex_input(self, command, kwargs):
        return kwargs["input"], command[-2] if "resume" in command else None

    def open_session(self, command, kwargs, sid):
        if not sid:
            self.sessions += 1
            sid = f"session-{self.sessions}"
        self.save_session(self.root / f"codex/sessions/rollout-1-{sid}.jsonl", command, "resume" in command)
        print(json.dumps({"type": "thread.started", "thread_id": sid}), file=kwargs["stdout"], flush=True)
        return sid

    def answer(self, command, kwargs, report):
        for event in (
            {"type": "item.completed", "item": {"type": "agent_message", "text": report}},
            {"type": "turn.completed"},
        ):
            print(json.dumps(event), file=kwargs["stdout"])

    def forget(self):
        shutil.rmtree(self.root / "codex")

    def main(self, *argv):
        self.assertEqual(run.main(list(argv)), 0, self.output.getvalue())
        return self.state()

    def state(self):
        return json.loads((self.out / "run.json").read_text())

    def resume(self, *extra):
        return self.main("resume", str(self.out), *extra)

    def interrupt(self, role, *argv, stop=KeyboardInterrupt, before=lambda work: None):
        def act(work):
            before(work)
            raise stop

        self.stop[role] = act
        if stop is KeyboardInterrupt:
            self.stopped(*(argv or self.start))
        else:
            with self.assertRaises(SystemExit):
                run.main(list(argv or self.start))

    def stopped(self, *argv):
        self.assertEqual(run.main(list(argv)), 130)
        self.assertEqual(self.state()["status"], "interrupted")

    def roles(self):
        return [(role, how) for role, how, _ in self.turns]

    def candidate(self, folder="properties/spec"):
        return {p.name: p.read_text() for p in (self.out / folder).iterdir()}

    def check_result(self, state):
        self.assertEqual(state["status"], "completed")
        self.assertEqual(self.candidate(), {"base.tla": "old\n" + "".join(f"{role}\n" for role in ORDER)})
        self.assertEqual((self.out / "bugs.md").read_text(), "NO BUGS\n")
        self.assertEqual((state["todo"], "step" in state), ([], False))
        self.assertEqual(state["checks"], {"sany-base": "completed", "probe": "completed"})
        known = (self.out / Path(state["reports"]["bugs"]).parent / "known.md").read_text()
        self.assertEqual([x for x in known.splitlines() if x[:1] == "#"], [f"# {role}" for role in ORDER[:-1]])

    def test_continue_the_interrupted_step_only(self):
        for index, role in enumerate(ORDER):
            with self.subTest(role=role):
                self.turns, self.out = [], self.root / f"run-{role}"
                self.start[2] = str(self.out)
                self.interrupt(role)
                self.check_result(self.resume())
                expected = [(name, "start") for name in ORDER]
                expected.insert(index + 1, (role, "resume"))
                self.assertEqual(self.roles(), expected)
                self.assertIn("stopped before it was finished", self.turns[index + 1][2])
                self.assertNotIn("The behavior model was revised", self.turns[index + 1][2])
                diff = (self.out / f"{index + 2:02}-{role}.diff").read_text()
                self.assertIn(f"+{role}\n", diff)
                self.assertEqual(diff.count("+old"), 0)

    def test_the_printed_command_resumes_the_run(self):
        self.out = self.root / "my run"
        self.start[2] = str(self.out)
        self.interrupt("actions")
        lines = self.output.getvalue().splitlines()
        command = shlex.split(lines[lines.index("Interrupted. Continue the run with:") + 1])
        self.assertEqual(command[:2], ["python3", run.__file__])
        self.check_result(self.main(*command[2:]))

    def test_interrupted_before_the_run_started(self):
        argv = patch("sys.argv", ["run.py", *self.start])
        stop = patch("shutil.copytree", side_effect=KeyboardInterrupt)
        with argv, stop, self.assertRaisesRegex(SystemExit, "Interrupted"):
            runpy.run_path(run.__file__, run_name="__main__")

    def test_interrupted_twice(self):
        self.interrupt("actions", stop=subprocess.CalledProcessError(75, "agent"))
        self.assertEqual(self.state()["status"], "failed")
        self.interrupt("actions", "resume", str(self.out))
        self.check_result(self.resume())
        self.assertEqual(
            self.roles()[:5],
            [("model", "start"), ("actions", "start"), ("actions", "resume"), ("actions", "resume")]
            + [("properties", "start")],
        )

    def test_a_kill_at_any_point(self):
        """Keep a copy of the run whenever it changes, and resume every copy like after a kill."""
        kept = []

        def keep():
            if (self.out / "run.json").exists():
                kept.append(self.root / f"kept-{len(kept)}")
                shutil.copytree(self.out, kept[-1])

        def watched(function):
            def call(*args, **kwargs):
                keep()
                result = function(*args, **kwargs)
                keep()
                return result

            return call

        self.on_call = keep
        names = ("save", "copy_suite", "hand_back")
        with patch.multiple(run, **{name: watched(getattr(run, name)) for name in names}):
            for role in ORDER:
                self.stop[role] = lambda work: keep()
            self.main(*self.start)
            for role in ("model", "properties"):
                self.main("repair", str(self.out), role, "feedback")
        self.assertGreater(len(kept), 100)
        self.on_call = lambda: None
        for folder in kept:
            with self.subTest(folder=folder.name):
                shutil.rmtree(self.out)
                folder.rename(self.out)
                state, self.turns = self.state(), []
                if state["status"] in ("completed", "needs_review"):
                    continue
                todo = [role for role in state["todo"] if role != "validate"]
                if state.get("step", {}).get("done"):
                    del todo[0]
                state = self.resume()
                self.assertEqual([role for role, _, _ in self.turns], todo)
                self.assertEqual(state["status"], "completed")
                lines = self.candidate()["base.tla"].splitlines()
                self.assertEqual(list(dict.fromkeys(lines)), ["old", *ORDER])

    def test_start_over_without_a_session(self):
        for role in ORDER:
            with self.subTest(role=role):
                self.turns, self.out = [], self.root / f"run-{role}"
                self.start[2] = str(self.out)
                self.interrupt(role, before=lambda work: (work / "new-source/code.go").write_text("probe"))
                self.forget()
                state = self.resume()
                self.check_result(state)
                self.assertEqual(self.roles().count((role, "start")), 2)
                self.assertNotIn("resume", [how for _, how in self.roles()])
                work = self.out / (role if role in run.ROLES else Path(state["reports"][role]).parent)
                self.assertEqual((work / "new-source/code.go").read_text(), "code")
                self.assertIn("no session to continue", self.output.getvalue())

    def test_start_over_on_request_or_with_changed_inputs(self):
        self.interrupt("actions", before=lambda work: (work / "model-scope.md").write_text("moved"))
        self.interrupt("bugs", "resume", str(self.out))
        self.assertIn("its inputs were changed", self.output.getvalue())
        self.check_result(self.resume("--fresh-context"))
        self.assertNotIn("resume", [how for _, how in self.roles()])

    def test_a_kill_while_a_step_starts_over(self):
        with patch.object(run, "hand_back", side_effect=[None, KeyboardInterrupt]):
            self.stopped(*self.start)
        self.assertTrue(self.state()["step"]["done"])
        with patch.object(run, "copy_suite", side_effect=KeyboardInterrupt):
            self.stopped("resume", str(self.out), "--fresh-context")
        shutil.rmtree(self.out / "properties/spec")
        self.resume()
        self.assertEqual(self.roles().count(("checking", "start")), 2)

    def test_a_kill_while_the_model_step_starts_over(self):
        self.interrupt("model")
        with patch.object(run, "copy_suite", side_effect=KeyboardInterrupt):
            self.stopped("resume", str(self.out), "--fresh-context")
        self.check_result(self.resume())
        self.assertEqual(self.candidate("01-model.interrupted/spec")["base.tla"], "old\nmodel\n")

    def test_a_finished_turn_does_not_need_its_session(self):
        with patch.object(run, "hand_back", side_effect=KeyboardInterrupt):
            self.stopped(*self.start)
        self.forget()
        self.check_result(self.resume())
        self.assertEqual(self.roles(), [(role, "start") for role in ORDER])

    def test_never_continue_the_session_of_another_step(self):
        def reuse(work):
            self.sessions = 0

        self.stop["model"] = reuse
        with self.assertRaisesRegex(SystemExit, "Unexpected session"):
            run.main(self.start)
        self.check_result(self.resume())
        self.assertEqual(self.roles()[1:3], [("actions", "start"), ("actions", "start")])

    def test_repair_keeps_its_feedback(self):
        for forget in (False, True):
            for role in run.ROLES:
                with self.subTest(role=role, forget=forget):
                    self.turns, self.out = [], self.root / f"run-{role}-{forget}"
                    self.start[2] = str(self.out)
                    self.main(*self.start)
                    self.turns = []
                    self.interrupt(role, "repair", str(self.out), role, "split the state")
                    if forget:
                        self.forget()
                        if role == "model":
                            with self.assertRaises(SystemExit):
                                self.resume()
                    state = self.resume()
                    self.assertEqual(state["status"], "completed")
                    self.assertEqual(self.roles()[:2], [(role, "resume"), (role, "start" if forget else "resume")])
                    self.assertTrue(all("split the state" in prompt for _, _, prompt in self.turns[:2]))
                    self.assertFalse(any("split the state" in prompt for _, _, prompt in self.turns[2:]))
                    if role == "model":
                        prompts = [prompt for name, how, prompt in self.turns if name == "properties"]
                        self.assertIn("The behavior model was revised", prompts[0])
                        self.assertEqual(len(prompts), 2 if forget else 1)
                        self.assertNotIn("The behavior model was revised", "".join(prompts[1:]))
                        self.assertEqual(self.candidate("previous-spec-07")["base.tla"].count("bugs"), 1)

    def test_tell_the_agent_why_its_result_was_rejected(self):
        (self.root / "case/spec/Extra.tla").write_text("extra")

        def empty(work):
            (work / "spec/base.tla").write_text("")

        def link(work):
            (work / "spec/base.tla").write_text("old\nmodel\nactions\n")
            (work / "spec/Extra.tla").unlink()
            (work / "spec/Extra.tla").symlink_to("base.tla")

        for action, reason, argv in (
            (empty, "left an empty model", self.start),
            (link, "replaced spec/Extra.tla with a symlink", ["resume", str(self.out)]),
        ):
            self.stop["actions"] = action
            with self.assertRaisesRegex(SystemExit, reason):
                run.main(argv)
        self.interrupt("actions", "resume", str(self.out), before=lambda work: (work / "spec/Extra.tla").unlink())
        self.check_result(self.resume())
        self.assertEqual([how for role, how in self.roles() if role == "actions"], ["start"] + ["resume"] * 3)
        self.assertIn("left an empty model", self.turns[2][2])
        self.assertIn("with a symlink", self.turns[3][2])
        self.assertNotIn("empty model", self.turns[3][2])
        self.assertNotIn("rejected", self.turns[4][2])

    def test_wait_for_an_agent_that_outlives_the_runner(self):
        """Its input or output stays open."""
        agents = []

        def outlive(command, **kwargs):
            if command[0] == "codex" or command[0].endswith("/claude-code.sh"):
                files = {"stdin": kwargs.get("stdin", subprocess.DEVNULL), "stdout": kwargs.get("stdout")}
                agents.append(subprocess.Popen(["sleep", "60"], **files))
                self.addCleanup(agents[-1].wait)
                self.addCleanup(agents[-1].kill)
            return self.fake(command, **kwargs)

        self.interrupt("actions")
        with patch.object(run.subprocess, "run", side_effect=outlive):
            self.interrupt("actions", "resume", str(self.out))
        with self.assertRaisesRegex(SystemExit, "still working"):
            self.resume()
        self.assertEqual(len(self.turns), 3)
        agents[-1].kill()
        agents[-1].wait()
        self.check_result(self.resume())

    def test_refusals(self):
        def refuse(message, *argv):
            with patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit) as stop:
                run.main([argv[0], str(self.out), *argv[1:]])
            self.assertIn(message, err.getvalue() + str(stop.exception))

        refuse("No started run", "resume")
        self.interrupt("model")
        refuse("Use resume", "check")
        refuse("Use resume", "repair", "model", "x")
        with (self.out / "run.lock").open() as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            refuse("still working", "resume")
        self.resume()
        refuse("finished", "resume")
        state = self.state() | {"status": "failed"}
        del state["todo"]
        (self.out / "run.json").write_text(json.dumps(state))
        refuse("before runs could be resumed", "resume")
        (self.out / "run.json").write_text("{")
        refuse("Expecting", "resume")
        self.assertEqual(len(self.turns), 6)


class ClaudeResumeTest(ResumeTest):
    agent = "claude-code"

    @staticmethod
    def flags(command):
        return dict(arg[2:].split("=", 1) for arg in command[1:])

    def claude_input(self, command):
        flags = self.flags(command)
        resume = Path(flags["resume-state"])
        sid = json.loads(resume.read_text())["session_id"] if resume.exists() else None
        return Path(flags["prompt-file"]).read_text(), sid

    def open_session(self, command, kwargs, sid):
        known = bool(sid)
        if not sid:
            self.sessions += 1
            sid = f"session-{self.sessions}"
            Path(self.flags(command)["resume-state"]).write_text(json.dumps({"session_id": sid}))
        self.save_session(self.root / f".claude/projects/work/{sid}.jsonl", command, known)
        return sid

    def answer(self, command, kwargs, report):
        Path(self.flags(command)["log"].removesuffix(".log") + ".last-message.txt").write_text(report)

    def forget(self):
        shutil.rmtree(self.root / ".claude")


if __name__ == "__main__":
    unittest.main()
