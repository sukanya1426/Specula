"""Update a TLA+ model and its properties for a code change, then look for bugs. The config names the steps."""

import argparse
import difflib
import fcntl
import hashlib
import json
import math
import os
import shutil
import subprocess
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryFile

import checking
import cost

HERE = Path(__file__).resolve().parent
ROLES = ("model", "properties")
STEPS = ("model", "actions", "properties", "checking", "bugs")
INPUTS = ("old-spec", "model-scope.md", "update.patch")
POLL_SECONDS = 5
REVISED = "The behavior model was revised. Review the fresh copy and reapply all justified property edits."
INTERRUPTED = (
    "The last turn of this session stopped before it was finished. Keep the work that is done, stop commands of that "
    "turn that still run, and finish the rest.\n"
)


class RejectedResult(ValueError):
    """The turn finished, but its suite cannot be used."""


def save(run, state):
    tmp = run / "run.json.tmp"
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(run / "run.json")


@contextmanager
def locked(path):
    """Hold a file of the run. A process that has it as input or output holds it too, after the runner is killed."""
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"The run or its agent is still working, see {path}") from None
        yield stream


def agent_file(run, state, turn):
    return run / (f"{turn}.prompt.md" if state.get("agent") else f"{turn}.jsonl")


def copy_input(src, dst):
    if src.is_symlink() or any(p.is_symlink() for p in src.rglob("*")):
        raise ValueError(f"Expected self-contained files under {src}")
    if src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copyfile(src, dst)


def prepare(case, run, config, model, review=False):
    for path in ("old-source", "new-source", "spec/base.tla", "model-scope.md"):
        if not (case / path).exists():
            raise ValueError(f"Missing input: {case / path}")
    if run.is_relative_to(case):
        raise ValueError("Choose a fresh output directory outside the input case")
    cfg = json.loads(config.read_text())
    if (
        not isinstance(cfg, dict)
        or not {"model", "checks"} <= set(cfg) <= {*STEPS, "checks", "prompts"}
        or not isinstance(cfg["checks"], dict)
        or not isinstance(cfg.setdefault("prompts", {}), dict)
    ):
        raise ValueError(
            "Expected model and checks in the config, optionally actions, properties, checking, bugs and prompts"
        )
    state = {"model": model, "config": cfg, "sessions": {}, "turns": [], "reports": {}, "checks": {}}
    state["round3_enabled"] = review or "checking" in cfg
    if state["round3_enabled"] and not Path(os.getenv("TLA2TOOLS", "")).is_file():
        raise ValueError("The TLC review requires TLA2TOOLS pointing to a local jar")
    cfg.setdefault("checking", [])
    prompts = [role for role in STEPS if role in cfg]
    for role in prompts:
        if not isinstance(cfg[role], list) or not all(isinstance(s, str) for s in cfg[role]):
            raise ValueError(f"Expected a list of skill paths for {role}")
    for name, command in cfg["checks"].items():
        if (
            not name.isidentifier()
            or not isinstance(command, list)
            or not command
            or not all(isinstance(s, str) for s in command)
        ):
            raise ValueError(f"Expected a named command argument list for {name}")
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    for role in prompts:
        skills = [(config.parent / path).read_text() for path in cfg[role]]
        text = (HERE / cfg["prompts"].get(role, f"{role}.md")).read_text()
        (run / f"{role}.prompt.md").write_text("\n\n".join([text, *skills]))
    inputs = run / "inputs"
    inputs.mkdir()
    for name in ("old-source", "new-source", "model-scope.md"):
        copy_input(case / name, inputs / name)
    copy_input(case / "spec", inputs / "old-spec")
    if (case / "update.patch").exists():
        copy_input(case / "update.patch", inputs / "update.patch")
    fill(run, run / "model", inputs / "old-spec")
    fill(run, run / "properties")
    return state


def fill(run, work, spec=None):
    """Give a step untouched sources and a suite without the state files of earlier TLC runs."""
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(run / "inputs", work)
    (work / "work").mkdir()
    if spec:
        copy_suite(spec, work / "spec")


def copy_suite(src, dst):
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("states", "*_TTrace_*"))


def protected(work):
    """Fingerprint the inputs that a step must leave alone. Everything else is free to use."""
    names = [*INPUTS, "known.md"]
    if work.name.startswith("checking-"):
        names += ["tools", "tlc", "observer.py", "history.py"]
    roots = [work / name for name in names]
    result = hashlib.sha256()
    for root in roots:
        for p in [root, *sorted(root.rglob("*"))] if root.is_dir() else [root]:
            if p.is_symlink():
                raise ValueError(f"Unexpected symlink {p}")
            if p.is_file():
                result.update(f"{p.relative_to(work)}\0{hashlib.sha256(p.read_bytes()).hexdigest()}\n".encode())
    return result.hexdigest()


def snapshot(work):
    return {
        p.name: p.read_bytes()
        for p in (work / "spec").iterdir()
        if p.suffix in {".tla", ".cfg"} and "_TTrace_" not in p.name and p.is_file() and not p.is_symlink()
    }


def record_changes(run, turn, before, after):
    """Keep the diff of a turn outside the workspace, including on a failed turn."""
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    if not changed:
        return
    with (run / f"{turn}.diff").open("x") as diff:
        for name in changed:
            lines = difflib.unified_diff(
                before.get(name, b"").decode().splitlines(keepends=True),
                after.get(name, b"").decode().splitlines(keepends=True),
                fromfile=f"a/spec/{name}" if name in before else "/dev/null",
                tofile=f"b/spec/{name}" if name in after else "/dev/null",
            )
            for line in lines:
                diff.write(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")


def edit(run, state, role, feedback="", workspace=None):
    step = state.get("step")
    if step and step["done"]:
        return
    work = workspace or (run / role)
    turn = f"{len(state['turns']) + 1:02}-{role}"
    if step:
        if step["session"]:
            problem = step.pop("problem", None)
            feedback += "\n" + (f"The result of the last turn was rejected: {problem}\n" if problem else INTERRUPTED)
    else:
        step = {
            "role": role,
            "workspace": work.name,
            "session": state["sessions"].get(role) if workspace is None else None,
            "resume": role if workspace is None else turn,
            "before": f"{turn}.before",
            "inputs": protected(work),
            "done": False,
        }
        copy_suite(work / "spec", run / step["before"] / "spec")
        state["step"] = step
    prior = step["session"]
    step["turn"] = turn
    state["turns"].append(turn)
    cost.begin(state, turn, prior)
    state["status"] = f"running {turn}"
    state["cost"] = cost.total(state)
    save(run, state)
    prompt = (run / f"{role}.prompt.md").read_text()
    if prior:
        prompt += "\n\nResume this role. Reread the current files before editing.\n" + feedback
    elif role in state["feedback"]:
        prompt += "\n\nspec/ holds the result of an earlier session. Revise it for this feedback.\n" + feedback
    print(f"{turn} {'resume' if prior else 'start'}", flush=True)
    original = snapshot(run / step["before"])
    if state.get("agent"):
        try:
            with cost.record(run, state, turn, prior):
                sid, report, log = adapter_turn(run, state, step["resume"], turn, work, prompt)
            completed = True
        finally:
            record_changes(run, turn, original, snapshot(work))
    else:
        command = [
            "codex",
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--sandbox",
            "workspace-write",
            "-c",
            'approval_policy="never"',
            "-c",
            "sandbox_workspace_write.network_access=true",
        ]
        if state["model"]:
            command += ["--model", state["model"]]
        if prior:
            command += ["resume", prior]
        log = agent_file(run, state, turn)
        try:
            with cost.record(run, state, turn, prior), locked(log) as stream:
                command.append("-")
                if cost.left(state) is None:
                    subprocess.run(command, input=prompt, text=True, cwd=work, stdout=stream, check=True)
                else:
                    limited_turn(run, state, turn, command, work, prompt, stream)
        finally:
            record_changes(run, turn, original, snapshot(work))
        sid, report, completed = None, "", False
        with log.open() as stream:
            for line in stream:
                event = json.loads(line)
                if event["type"] == "thread.started":
                    sid = event["thread_id"]
                elif event["type"] == "item.completed" and event["item"]["type"] == "agent_message":
                    report = event["item"]["text"].strip()
                elif event["type"] == "turn.completed":
                    completed = True
    if not sid or not report or not completed:
        raise ValueError(f"Incomplete turn, see {log}")
    if (prior and sid != prior) or (not prior and sid in state["sessions"].values()):
        raise ValueError(f"Unexpected session for {turn}")
    if protected(work) != step["inputs"]:
        raise ValueError(f"{turn} changed its inputs")
    base = work / "spec/base.tla"
    if base.is_symlink():
        raise RejectedResult(f"{turn} left a symlink at spec/base.tla")
    if not base.is_file() or not base.read_text().strip():
        raise RejectedResult(f"{turn} left an empty model")
    state["sessions"][role] = sid
    output = work / "report.md" if workspace else run / f"{role}.md"
    output.write_text(report + "\n")
    state.setdefault("reports", {})[role] = str(output.relative_to(run))
    step["done"] = True
    save(run, state)


def limited_turn(run, state, turn, command, work, prompt, stream):
    """Run a Codex turn and stop it at the cost limit."""
    with TemporaryFile("w+") as stdin:
        stdin.write(prompt)
        stdin.seek(0)
        with subprocess.Popen(command, cwd=work, stdin=stdin, stdout=stream) as process:
            try:
                while True:
                    try:
                        process.wait(timeout=POLL_SECONDS)
                        break
                    except subprocess.TimeoutExpired:
                        cost.watch(run, state, turn, state["step"]["session"])
            except cost.LimitReached:
                process.terminate()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=10)
                raise
            finally:
                process.kill()
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command)


def adapter_turn(run, state, resume_name, turn, work, prompt):
    """Run one turn through Specular's adapter for the agent. Its files stay in the run directory.

    A session keeps its resume state in run/<resume_name>.resume.json: the model and property roles reuse theirs
    on repair, and every turn of the other steps starts a session of its own.
    """
    prompt_file, log = agent_file(run, state, turn), run / f"{turn}.log"
    prompt_file.write_text(prompt)
    resume = run / f"{resume_name}.resume.json"
    command = [
        str(HERE.parents[2] / "scripts/launch/adapters" / f"{state['agent']}.sh"),
        f"--prompt-file={prompt_file}",
        f"--log={log}",
        f"--resume-state={resume}",
        f"--effort={state['effort']}",
        # Pass this even when it is empty: without the flag, the adapter reads CLAUDE_MODEL.
        f"--model={state['model'] or ''}",
    ]
    if state.get("claude_alias"):
        command.append(f"--claude-alias={state['claude_alias']}")
    # No --max-budget: Claude Code tells the model what is left, and the model then skips checks.
    with locked(prompt_file) as stream:
        subprocess.run(command, cwd=work, stdin=stream, check=True)
    answer = run / f"{turn}.last-message.txt"
    report = answer.read_text().strip() if answer.is_file() else ""
    sid = json.loads(resume.read_text()).get("session_id") if resume.is_file() else None
    return sid, report, log


def session_of(run, state, step):
    """The session of an interrupted turn, if the agent saved it and no other step uses it."""
    sid = step["session"]
    if not sid and state.get("agent"):
        sid = cost.load(run / f"{step['resume']}.resume.json").get("session_id")
    elif not sid and (log := run / f"{step['turn']}.jsonl").is_file():
        sid = next((event["thread_id"] for event in cost.events(log) if event.get("type") == "thread.started"), None)
    others = [other for role, other in state["sessions"].items() if role != step["role"]]
    return sid if sid and sid not in others and cost.session_saved(state, sid) else None


def reopen(run, state, fresh):
    """Continue the session of an interrupted turn. Without one, or with changed inputs, begin its step again."""
    step = state.get("step")
    if not step:
        return
    with locked(agent_file(run, state, step["turn"])):
        pass
    fresh = fresh or step.get("restart")
    if step["done"] and not fresh:
        return
    cost.recover(run, state, step["turn"], step["session"])
    work = run / step["workspace"]
    if not fresh:
        step["session"] = session_of(run, state, step)
        try:
            unchanged = protected(work) == step["inputs"]
        except ValueError:
            unchanged = False
        if step["session"] and unchanged:
            return
        reason = "its inputs were changed" if step["session"] else "it has no session to continue"
        print(f"{step['turn']} starts over: {reason}", flush=True)
    step["restart"] = True
    save(run, state)
    if step["role"] in ROLES:
        # These steps keep one workspace and one session file for the whole run.
        aside = run / f"{step['turn']}.interrupted"
        if work.exists() and not aside.exists():
            work.rename(aside)
        fill(run, work, run / step["before"] / "spec")
        resume = run / f"{step['resume']}.resume.json"
        if resume.exists():
            resume.rename(run / f"{step['turn']}.resume.json")
        state["sessions"].pop(step["role"], None)
    else:
        copy_suite(run / step["before"] / "spec", run / "properties/spec")
    del state["step"]
    save(run, state)


def open_workspace(run, state, role, spec):
    if "step" in state:
        return run / state["step"]["workspace"], False
    work = run / f"{role}-{len(state['turns']) + 1:02}"
    fill(run, work, spec)
    return work, True


def update_model(run, state):
    edit(run, state, "model", state["feedback"].get("model", ""))
    target = run / "properties/spec"
    previous = run / f"previous-spec-{len(state['turns']):02}"
    if "model" in state["feedback"] and target.exists() and not previous.exists():
        target.rename(previous)
    copy_suite(run / "model/spec", target)


def update_properties(run, state):
    edit(run, state, "properties", state["feedback"].get("properties", REVISED if state["feedback"] else ""))


def test_actions(run, state):
    """Compare the model with the real code in a fresh workspace and hand back the repaired suite."""
    work, _ = open_workspace(run, state, "actions", run / "model/spec")
    edit(run, state, "actions", workspace=work)
    hand_back(run, work)


def validate(run, state):
    state["status"] = "validating"
    save(run, state)
    spec = run / "properties/spec"
    folder = run / f"checks-{len(state['turns']):02}"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    checks = {}
    if jar := state.get("tla2tools"):
        for name in ("base", "Update"):
            if (spec / f"{name}.tla").exists():
                checks[f"sany-{name}"] = ["java", "-cp", jar, "tla2sany.SANY", f"{name}.tla"]
    checks.update(state["config"]["checks"])
    env = os.environ.copy()
    if jar:
        env["TLA2TOOLS"] = jar
    for name, args in checks.items():
        cmd = [
            s.replace("{spec}", str(spec)).replace("{out}", str(folder / name)).replace("{research}", str(HERE.parent))
            for s in args
        ]
        log = folder / f"{name}.log"
        with log.open("w") as stream:
            result = subprocess.run(cmd, cwd=spec, stdout=stream, stderr=subprocess.STDOUT, env=env)
        failed = result.returncode != 0
        if name.startswith("sany-"):
            output = log.read_text(errors="replace")
            failed |= (
                f"Semantic processing of module {args[-1][:-4]}" not in output
                or "*** Errors:" in output
                or "Semantic errors" in output
            )
        state["checks"][name] = "failed" if failed else "completed"
        save(run, state)
        print(name, state["checks"][name], log, flush=True)


def check_candidate(run, state):
    """Review the suite in a fresh workspace. Its fixes become part of the candidate."""
    work, new = open_workspace(run, state, "checking", run / "properties/spec")
    if new:
        state["round3"] = {"workspace": work.name, "report": f"{work.name}/report.md"}
        state["round3"]["tlc_sha256"] = checking.install(work, state.get("tla2tools"))
    edit(run, state, "checking", workspace=work)
    checking.inventory(work)
    state["round3"].update(checking.finalize(work, (work / "report.md").read_text()))
    hand_back(run, work)
    print("TLC review:", work / "report.md", work / ".runs/report.json")


def hand_back(run, work):
    """Make the suite of a finished step the candidate."""
    before = snapshot(run / "properties")
    after = snapshot(work)
    if "base.tla" not in after:
        raise RejectedResult(f"{work.name} must include a regular file named spec/base.tla")
    removed = before.keys() - after.keys()
    for name in removed:
        if (work / "spec" / name).is_symlink():
            raise RejectedResult(f"{work.name} replaced spec/{name} with a symlink")
    # Remove old names first so case-only renames work on case-insensitive filesystems.
    for name in removed:
        (run / "properties/spec" / name).unlink()
    for name, content in after.items():
        (run / "properties/spec" / name).write_bytes(content)


def find_bugs(run, state):
    """Look for bugs in a fresh workspace and collect those of all steps in one list."""
    work, new = open_workspace(run, state, "bugs", run / "properties/spec")
    if new:
        reports = [(role, path) for role, path in state["reports"].items() if role != "bugs"]
        known = [f"# {role}\n\n{(run / path).read_text()}" for role, path in reports]
        (work / "known.md").write_text("\n".join(known))
    edit(run, state, "bugs", workspace=work)
    hand_back(run, work)
    shutil.copyfile(work / "report.md", run / "bugs.md")
    print("Bugs:", run / "bugs.md")


def plan(state, first, feedback=None):
    """List the steps to run from the given one on. Each one leaves the list when it is finished."""
    enabled = {*state["config"], "checking"} if state.get("round3_enabled") else {*state["config"]} - {"checking"}
    state["todo"] = [step for step in STEPS[STEPS.index(first) :] if step in enabled] + ["validate"]
    state["feedback"] = {} if feedback is None else {first: feedback}
    state["status"] = "running"


def run_steps(run, state):
    steps = {
        "model": update_model,
        "actions": test_actions,
        "properties": update_properties,
        "checking": check_candidate,
        "bugs": find_bugs,
        "validate": validate,
    }
    while state["todo"]:
        if state["todo"][0] != "validate" and not state.get("step", {}).get("done"):
            cost.enforce(state)
        steps[state["todo"][0]](run, state)
        del state["todo"][0]
        state.pop("step", None)
        save(run, state)


def needs_review(run, state):
    return (
        bool(state.get("round3", {}).get("review"))
        or "failed" in state["checks"].values()
        or ("bugs" in state["config"] and (run / "bugs.md").read_text().splitlines()[0].strip("#* ") != "NO BUGS")
    )


def dollars(text):
    if text == "none":
        return None
    value = float(text)
    if not 0.01 <= value < math.inf:
        raise ValueError
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    start = commands.add_parser("start")
    start.add_argument("case", type=Path)
    start.add_argument("run", type=Path)
    start.add_argument("--config", type=Path, default=HERE / "default.json")
    start.add_argument("--model")
    start.add_argument("--round3", action="store_true", help="Add the TLC review if the config does not list it")
    start.add_argument("--agent", choices=["claude-code"], help="Run every step through this Specular adapter")
    start.add_argument("--effort", help="Reasoning effort for --agent (default: high)")
    start.add_argument("--claude-alias", help="Claude configuration directory ~/.NAME for --agent claude-code")
    check = commands.add_parser("check", help="Check a finished run again in a fresh workspace")
    check.add_argument("run", type=Path)
    repair = commands.add_parser("repair")
    repair.add_argument("run", type=Path)
    repair.add_argument("role", choices=ROLES)
    repair.add_argument("feedback")
    resume = commands.add_parser("resume", help="Continue an interrupted, failed or incomplete run")
    resume.add_argument("run", type=Path)
    resume.add_argument("--fresh-context", action="store_true", help="Begin the interrupted step again")
    for command in commands.choices.values():
        command.add_argument(
            "--cost-limit",
            type=dollars,
            default=argparse.SUPPRESS,
            metavar="USD",
            help="Stop when the whole run has cost this much, at least 0.01, or none for no limit",
        )
    args = parser.parse_args(argv)
    run = args.run.resolve()
    if args.action == "start":
        if args.agent:
            # Settle these once, as the adapter would. Later turns, also of check and repair, take them from run.json.
            args.model = args.model or os.getenv("CLAUDE_MODEL")
            args.claude_alias = args.claude_alias or os.getenv("CLAUDE_ALIAS") or "claude"
        elif args.effort or args.claude_alias:
            parser.error("--effort and --claude-alias require --agent")
        try:
            state = prepare(args.case.resolve(), run, args.config.resolve(), args.model, args.round3)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if args.agent:
            state.update(agent=args.agent, effort=args.effort or "high", claude_alias=args.claude_alias)
    elif not (run / "run.json").is_file():
        parser.error(f"No started run in {run}")
    with locked(run / "run.lock"):
        if args.action != "start":
            try:
                state = json.loads((run / "run.json").read_text())
            except (OSError, ValueError) as error:
                parser.error(str(error))
            finished = state["status"] in ("completed", "needs_review")
            if args.action == "resume" and finished:
                parser.error("The run is finished. Use check or repair")
            if args.action == "resume" and "todo" not in state:
                parser.error("The run was started before runs could be resumed")
            if args.action != "resume" and not finished:
                parser.error("Check or repair requires a finished run. Use resume to finish it")
        if "cost_limit" in args:
            state["cost_limit_usd"] = args.cost_limit
        if args.action in ("check", "repair"):
            try:
                cost.enforce(state)
            except cost.LimitReached as error:
                parser.error(str(error))
        if args.action == "start":
            plan(state, "model")
        elif args.action == "check":
            state["round3_enabled"] = True
            plan(state, "checking")
        elif args.action == "repair":
            if args.role not in state["sessions"]:
                parser.error(f"No {args.role} session to resume")
            plan(state, args.role, args.feedback)
        if args.action in ("start", "repair"):
            state["checks"] = {}
            state.pop("round3", None)
        if jar := os.getenv("TLA2TOOLS"):
            state["tla2tools"] = str(Path(jar).resolve())
        if state.get("round3_enabled") and not Path(state.get("tla2tools") or "").is_file():
            parser.error("The TLC review requires TLA2TOOLS pointing to a local jar")
        return execute(run, state, args.action == "resume" and args.fresh_context)


def execute(run, state, fresh_context=False):
    try:
        reopen(run, state, fresh_context)
        run_steps(run, state)
        state["status"] = "needs_review" if needs_review(run, state) else "completed"
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        state["status"] = "failed"
        if isinstance(error, RejectedResult):
            state["step"].update(done=False, problem=str(error))
        raise SystemExit(f"{error} (see {run}). Use resume to continue the run") from error
    except cost.LimitReached as error:
        state["status"] = "incomplete"
        print(f"Incomplete run: {error} (see {run})")
        return 3
    finally:
        save(run, state)
        print(cost.describe(cost.total(state)))
    if not state["checks"] and not state.get("round3_enabled"):
        print("No validation checks configured")
    for reason in state.get("round3", {}).get("review", []):
        print("Review required:", reason)
    print(state["status"], run / "properties/spec")
    return 2 if state["status"] == "needs_review" else 0


if __name__ == "__main__":
    raise SystemExit(main())
