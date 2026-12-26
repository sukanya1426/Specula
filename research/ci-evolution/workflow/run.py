"""Update a TLA+ model and its properties for a code change, then look for bugs. The config names the steps."""

import argparse
import difflib
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import checking
import cost

HERE = Path(__file__).resolve().parent
ROLES = ("model", "properties")
STEPS = ("model", "actions", "properties", "checking", "bugs")
INPUTS = ("old-spec", "model-scope.md", "update.patch")


def save(run, state):
    tmp = run / "run.json.tmp"
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(run / "run.json")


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
    shutil.copytree(run / "inputs", work)
    (work / "work").mkdir()
    if spec:
        copy_suite(spec, work / "spec")


def copy_suite(src, dst):
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("states", "*_TTrace_*"))


def protected(work):
    """Fingerprint the inputs that a step must leave alone. Everything else is free to use."""
    names = [*INPUTS, "known.md"]
    if work.name.startswith("checking-"):
        names += ["tools", "tlc", "observer.py", "history.py"]
    roots = [work / name for name in names]
    result = {}
    for root in roots:
        for p in [root, *root.rglob("*")] if root.is_dir() else [root]:
            if p.is_symlink():
                raise ValueError(f"Unexpected symlink {p}")
            if p.is_file():
                result[p.relative_to(work)] = hashlib.sha256(p.read_bytes()).digest()
    return result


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
    work = workspace or (run / role)
    before = protected(work)
    prior = state["sessions"].get(role) if workspace is None else None
    turn = f"{len(state['turns']) + 1:02}-{role}"
    state["turns"].append(turn)
    state["status"] = f"running {turn}"
    state["cost"] = cost.total(state)
    save(run, state)
    prompt = (run / f"{role}.prompt.md").read_text()
    if prior:
        prompt += "\n\nResume this role. Reread the current files before editing.\n" + feedback
    print(f"{turn} {'resume' if prior else 'start'}", flush=True)
    original = snapshot(work)
    if state.get("agent"):
        try:
            with cost.record(run, state, turn, prior):
                sid, report, log = adapter_turn(run, state, role if workspace is None else turn, turn, work, prompt)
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
        log = run / f"{turn}.jsonl"
        try:
            with cost.record(run, state, turn, prior), log.open("x") as stream:
                subprocess.run(
                    [*command, "-"],
                    input=prompt,
                    text=True,
                    cwd=work,
                    stdout=stream,
                    check=True,
                )
        except subprocess.CalledProcessError as error:
            if reason := failure(log):
                raise ValueError(f"{turn} failed: {reason}") from error
            raise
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
    if protected(work) != before:
        raise ValueError(f"{turn} changed its inputs")
    base = work / "spec/base.tla"
    if base.is_symlink():
        raise ValueError(f"{turn} left a symlink at spec/base.tla")
    if not base.read_text().strip():
        raise ValueError(f"{turn} left an empty model")
    state["sessions"][role] = sid
    output = work / "report.md" if workspace else run / f"{role}.md"
    output.write_text(report + "\n")
    state.setdefault("reports", {})[role] = str(output.relative_to(run))
    save(run, state)


def failure(log):
    """The reason that Codex gave for a failed turn."""
    for event in cost.events(log):
        if event.get("type") == "turn.failed":
            return (event.get("error") or {}).get("message")
    return None


def adapter_turn(run, state, resume_name, turn, work, prompt):
    """Run one turn through Specular's adapter for the agent. Its files stay in the run directory.

    A session keeps its resume state in run/<resume_name>.resume.json: the model and property roles reuse theirs
    on repair, and every turn of the other steps starts a session of its own.
    """
    prompt_file, log = run / f"{turn}.prompt.md", run / f"{turn}.log"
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
    subprocess.run(command, cwd=work, stdin=subprocess.DEVNULL, check=True)
    answer = run / f"{turn}.last-message.txt"
    report = answer.read_text().strip() if answer.is_file() else ""
    sid = json.loads(resume.read_text()).get("session_id") if resume.is_file() else None
    return sid, report, log


def test_actions(run, state):
    """Compare the model with the real code in a fresh workspace and hand back the repaired suite."""
    work = run / f"actions-{len(state['turns']) + 1:02}"
    fill(run, work, run / "model/spec")
    edit(run, state, "actions", workspace=work)
    hand_back(run, work)


def validate(run, state):
    spec = run / "properties/spec"
    folder = run / f"checks-{len(state['turns']):02}"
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
    name = f"checking-{len(state['turns']) + 1:02}"
    work = run / name
    fill(run, work, run / "properties/spec")
    info = {"workspace": name, "report": f"{name}/report.md"}
    state["round3"] = info
    info["tlc_sha256"] = checking.install(work, state.get("tla2tools"))
    edit(run, state, "checking", workspace=work)
    checking.inventory(work)
    info.update(checking.finalize(work, (work / "report.md").read_text()))
    hand_back(run, work)
    print("TLC review:", work / "report.md", work / ".runs/report.json")
    return bool(info["review"])


def hand_back(run, work):
    """Make the suite of a finished step the candidate."""
    before = snapshot(run / "properties")
    after = snapshot(work)
    if "base.tla" not in after:
        raise ValueError(f"{work.name} must include a regular file named spec/base.tla")
    removed = before.keys() - after.keys()
    for name in removed:
        if (work / "spec" / name).is_symlink():
            raise ValueError(f"{work.name} replaced spec/{name} with a symlink")
    # Remove old names first so case-only renames work on case-insensitive filesystems.
    for name in removed:
        (run / "properties/spec" / name).unlink()
    for name, content in after.items():
        (run / "properties/spec" / name).write_bytes(content)


def find_bugs(run, state):
    """Look for bugs in a fresh workspace and collect those of all steps in one list."""
    work = run / f"bugs-{len(state['turns']) + 1:02}"
    fill(run, work, run / "properties/spec")
    known = [f"# {role}\n\n{(run / path).read_text()}" for role, path in state["reports"].items() if role != "bugs"]
    (work / "known.md").write_text("\n".join(known))
    edit(run, state, "bugs", workspace=work)
    hand_back(run, work)
    shutil.copyfile(work / "report.md", run / "bugs.md")
    print("Bugs:", run / "bugs.md")
    return (run / "bugs.md").read_text().splitlines()[0].strip("#* ") != "NO BUGS"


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
        role, feedback = "model", ""
    else:
        try:
            state = json.loads((run / "run.json").read_text())
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if state["status"] not in ("completed", "needs_review"):
            parser.error("Check or repair requires a finished pair of sessions")
        if args.action == "check":
            state["round3_enabled"] = True
        else:
            role, feedback = args.role, args.feedback
            if role not in state["sessions"]:
                parser.error(f"No {role} session to resume")
    if jar := os.getenv("TLA2TOOLS"):
        state["tla2tools"] = str(Path(jar).resolve())
    if state.get("round3_enabled") and not Path(state.get("tla2tools") or "").is_file():
        parser.error("The TLC review requires TLA2TOOLS pointing to a local jar")
    try:
        if args.action != "check":
            state["checks"] = {}
            state.pop("round3", None)
            if role == "model":
                edit(run, state, "model", feedback)
                target = run / "properties/spec"
                if target.exists():
                    target.rename(run / f"previous-spec-{len(state['turns']):02}")
                copy_suite(run / "model/spec", target)
                if "actions" in state["config"]:
                    test_actions(run, state)
                feedback = (
                    "The behavior model was revised. Review the fresh copy and reapply all justified property edits."
                )
            if "properties" in state["config"]:
                edit(run, state, "properties", feedback)
        review = check_candidate(run, state) if state.get("round3_enabled") else False
        if "bugs" in state["config"]:
            review |= find_bugs(run, state)
        state["status"] = "validating"
        save(run, state)
        validate(run, state)
        review |= "failed" in state["checks"].values()
        state["status"] = "needs_review" if review else "completed"
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        state["status"] = "failed"
        raise SystemExit(f"{error} (see {run})") from error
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
