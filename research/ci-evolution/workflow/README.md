# Model updates and bug hunting for a PR

Update a model and its properties for one code change, then use them to find bugs. Each step is a fresh session with its own copy of the sources and the suite. Python prepares the workspaces, loads the selected skills and runs optional checks.

| Step | Default skills | Result |
|---|---|---|
| [Model](model.md) | [Action notes](../assumption-maintenance/action-notes/SKILL.md), [scope](skills/update-scope.md), [assumptions](../assumption-maintenance/review-assumptions/SKILL.md) | A revised `spec/` with its action notes refreshed |
| [Action testing](actions.md) | [Faithfulness](skills/spec-code-faithfulness.md) | The model repaired where it differs from the code |
| [Properties and model checking](properties-and-checking.md) | [Property update](../invariant-evolution/property-update/SKILL.md), [TLC Watch](watch/README.md) | Properties that fit the new code, checked with TLC, plus model repairs with evidence |
| [Bugs](bugs.md) | none | One list of the bugs that all steps found, in `bugs.md` |

Every step may build and run the code, write tests and run TLC. No step may change a guard, a bound or a property just to make a check pass. A step receives the suite of the step before it, whose action notes carry its assumptions, but not its report or conversation. Only the last step also gets the earlier reports, so that it looks for new bugs and can collect all of them. The runner fails a turn that changes `old-spec/`, `model-scope.md` or `update.patch`. The workspaces share a host and do not provide read isolation.

## Before the first update

Add [action notes](../assumption-maintenance/action-notes/) to the model once. They record which code each action models and which simplifications and assumptions it depends on. The model step rechecks them on every update. Without them the workflow still runs, and the model step adds notes only to the operators it touches.

## Start

Use Python 3.10+ and a signed-in Codex CLI supporting `exec --json` and `exec resume`. Run from `research/ci-evolution/workflow`. Use a self-contained case directory without symlinks.

```text
case/
  old-source/
  new-source/
  spec/base.tla      plus any wrappers and configurations
  model-scope.md
  update.patch       optional; `git show` output names the new commit for the notes
```

```sh
export TLA2TOOLS=/path/to/tla2tools.jar
python3 run.py start /path/to/case /path/to/new-run
```

Choose a fresh output directory outside the case. Add `--model NAME` to select the LLM for all steps. `TLA2TOOLS` needs an absolute path, and the TLC steps need the full JDK. Set `TLC_COMMUNITY_MODULES` if a suite needs the extra modules.

To run every step with Claude Code instead, add `--agent claude-code`. Each turn then goes through Specular's adapter, `scripts/launch/adapters/claude-code.sh`. The run directory keeps the prompt of each turn in `NN-role.prompt.md`, its log, final answer and usage in `NN-role.log`, `NN-role.last-message.txt` and `NN-role.usage.json`, and the session in `role.resume.json` for the model and property steps, which `repair` resumes, or in `NN-role.resume.json` for the others. `--effort` sets the reasoning effort, `high` by default. `--claude-alias NAME` uses the Claude configuration in `~/.NAME`, so that your own settings, hooks and plugins stay out of the run. Claude Code still reads `.claude/` and `CLAUDE.md` in the folders above the run directory, so choose one outside your projects. Unlike Codex, this path does not limit writes to the workspace. A failed adapter call fails the run.

Read **`bugs.md`** in the run directory first. For each bug it says what goes wrong, where, whether this update brought it in, and whether the evidence is a run of the real code, a TLC trace or reading. The updated suite is in **`properties/spec/`**. For the next update, copy that suite into the next input case. Review notes with an `open` line first. The ones that ask for a comparison with the code are leads for [action testing](../action-testing/).

The run directory also holds the exact prompts, session IDs, command events and check logs. Keep it private. Exit 0 means the workflow completed. It makes no claim of model equivalence. Exit 2 on a completed run with `needs_review` indicates a listed bug, a failed check or a finding of the TLC review. Inspect `run.json` and the corresponding log. Exit 3 means that the run is `incomplete` because of its [cost limit](#cost-limit).

## Read the check, or run it again

Read the latest `checking-NN/report.md`, `.runs/evidence.csv` and `.runs/report.json` inside the indicated directory. To check a finished run again, use the following command. The bug step follows if the config has one.

```sh
python3 run.py check /path/to/existing-run
```

Each check starts from a copy of `properties/spec/` with the old model and source snapshots. Its fixes go back into `properties/spec/`, with the diff in `NN-checking.diff`. Earlier reports and conversations stay outside that workspace.

The run returns `needs_review` when the final suite does not parse, or when the report flags an issue, a declared scenario lacks joint evidence, required state invariants lack measured returns, or a watched or supplied property fails. Scope, replay and temporal obligations remain subject to review. A completed check describes the explored scope only.

## Cost

The runner prints the estimated cost of the run at the end. `run.json` holds the total under `cost`, and the time, tokens and cost of every turn under `usage`, including failed turns and repairs. The time is missing if the runner itself was killed.

- Codex reports no cost. The runner prices each request in the session files under `CODEX_HOME`, including those of subagents, at [OpenAI list prices](../../../docs/agents/codex.md#pricing-updates). It assumes the default lifetime for cache writes.
- With `--agent claude-code`, the runner takes the estimate of Claude Code from the adapter's usage file. For a stopped turn, it reads what Claude Code saved in the session.

A total marked `incomplete` leaves something out or is uncertain. This happens when a turn was stopped or failed, when a model has no known price, or when a run has turns from before the cost was recorded.

### Cost limit

Add `--cost-limit USD` to stop a run when it has cost that much. There is no limit by default.

```sh
python3 run.py start /path/to/case /path/to/new-run --cost-limit 20
python3 run.py resume /path/to/new-run --cost-limit 30
```

A run that reaches its limit ends as `incomplete` and keeps its work. Raise the limit with `resume`, as in the second command, or remove it with `--cost-limit none`. The limit covers everything the run directory has cost, including earlier turns, `check` and `repair`. It stays in place until it is changed.

- With Codex, the runner checks the cost every few seconds and stops the step. Codex saves the cost of a request only when the commands it started have finished, so the final cost can be a little higher than the limit.
- With `--agent claude-code`, the runner checks the limit before each step. A step that has started is finished, so the final cost can be higher by up to one step. The budget option of Claude Code is not used, because it tells the model how much is left, and the model then skips checks to save money.
- The limit uses the same estimates as above. It cannot count a Claude Code turn that was killed before it saved its cost. If the price of a model is unknown, the run stops as `incomplete`.
- If the last agent step just reaches the limit but finishes, the run completes as usual.

## Resume

A run can stop early, for example after Ctrl-C, a crash, a usage limit, a cost limit or a failed step. Continue it on the same machine and account:

```sh
python3 run.py resume /path/to/new-run
```

Finished steps are not run again. The interrupted step continues in its own session and workspace, as a new turn. The model and the other settings stay those of the run. This also works for an interrupted `check` or `repair`.

The interrupted step starts over in a new session and a fresh workspace if its session was not saved or if its inputs were changed. Use `--fresh-context` to start it over yourself, for example when the session fails again and again. The old workspace stays in the run directory: as `NN-role.interrupted/` for the model and property steps, and under its own name for the others. `NN-role.before/` holds the suite that a step started with.

`resume` refuses while the run or its agent is still working, because an agent can outlive a killed runner. A TLC call that was killed counts as incomplete, so the TLC review can then end with `needs_review`.

## Review the changes

Each turn that edits the suite leaves a diff such as `01-model.diff` or `03-checking.diff`. The report of the same turn explains the changes. After an interruption, the diff of the resumed turn covers the whole step. The suite of the model step stays in `model/spec/`.

## Swap components

The config names the steps that run. Remove the entry of a step to leave it out. In the default config, `checking` holds the property update as well.

- [separate-properties.json](separate-properties.json) updates the [properties](properties.md) in a session of their own and ends with a [TLC review](checking.md).
- [three-steps.json](three-steps.json) updates the [model and its properties](update.md) in one session, tests the actions, and ends with a [review](review.md) that questions the properties and searches with TLC.

Add `"bugs": []` to either of them to look for bugs at the end. A config without `checking` runs without TLC review and does not need `TLA2TOOLS`. `--round3` adds the review to such a run.

Copy [default.json](default.json) beside it and pass `--config experiment.json`. Replace a skill path to try a different method, or remove it to disable that guidance. `prompts` replaces the instructions of a step by another file of this directory. Paths are relative to the configuration file. An empty list keeps the role instructions alone. The skills in `skills/` are versions of the research skills without their limits on scope and checking.

To add a tool, put an argument list under `checks`. For example, on a suite that defines `AffectedActions` and has checking configurations, use this entry for [update coverage](../update-coverage/).

```json
{
  "coverage": ["python3", "{research}/update-coverage/check.py", "{spec}",
               "--seconds", "10", "--retry-seconds", "0", "--out", "{out}"]
}
```

Use a trusted configuration. Each command runs directly in the final spec directory. The runner expands `{research}` to this research tree, `{spec}` to the candidate directory and `{out}` to a fresh path for the tool. A nonzero exit requests review. Inspect the report for coverage gaps even when the command succeeds.

## Repair

Use the original machine and account. Supply the specific evidence.

```sh
python3 run.py repair /path/to/new-run model "The current state merges two request identities. Separate them."
```

A model repair resumes the model step, archives the previous candidate in `previous-spec-*/` and runs the later steps again on the revised model. With a separate property step, `repair RUN properties "..."` resumes only that step and the ones after it. In the default flow, `check` repeats the property step in a fresh session. Feedback is manual so a counterexample can be investigated before a property changes.

Run `python3 -m unittest` for offline tests. Set `TLA2TOOLS` to include real TLC integration tests. Project-specific action and trace adapters and automatic routing of counterexamples remain TODOs. The [contract experiment](../model-update/delta-contract/) uses a separate multi-step protocol.
