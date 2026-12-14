# pbt-agents

AI Disclosure: Most of the code and documentation in this repository was AI-generated with some human review.

## Setup

You need macOS or Linux, [uv](https://docs.astral.sh/uv/), Docker, and Claude Code for the agent stages. All commands run from the repository root.

```bash
brew install uv                              # or: curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync                                      # installs Python 3.13 and the dependencies into .venv
docker build -t pbt-sandbox docker/sandbox   # the sandbox image (start Docker first)
uv run python -m pbt_agents.mutate           # ~5 min: downloads HumanEval+, builds the mutants, writes the private canonical file
uv run python -m pbt_agents.private status   # humanevalplus should be present with 469 rows
```

`mutate` rewrites `data/humanevalplus_mutants.jsonl`; with the default seed the file comes out identical to the committed one (`git diff data/` is empty). The canonical solutions go to `~/.cache/pbt-agents/mutants_full.jsonl`, outside the project. Without that file the harness skips its canonical sanity check and `repair evaluate` cannot score repairs against the canonical solution.

The second bug source, the human-written bugs of HumanEvalPack, is built separately and kept apart from the mutants (own public file, private file, ids and run directories, see [docs/HUMANEVALPACK.md](docs/HUMANEVALPACK.md)):

```bash
uv run python -m pbt_agents.humanevalpack    # writes data/humanevalpack_bugs.jsonl; `private status` then shows 161 rows for humanevalpack
```

Check that the sandbox works:

```bash
echo 'print(1+1)' | uv run python -m pbt_agents.sandbox.runner -     # prints 2; exit code 125 means Docker is not reachable
```

## Running

### Reproduce experiments

To reproduce the experiments in our report, run the following commands after setting up the current repository and opening it in Claude Code:
```
/pbt-repair sample=100 seed=1 source=humanevalplus model=haiku effort=low
/pbt-repair sample=100 seed=1 source=humanevalpack model=haiku effort=low
```

### Quick check without any LLM calls

This runs the committed sample witnesses (HumanEval/0, /12 and /20) through the harness and the vote, in the sandbox:

```bash
uv run python -m pbt_agents.harness data/witnesses_sample.json --mutants data/humanevalplus_mutants.jsonl \
  --votes-out /tmp/votes.jsonl --jobs-out /tmp/jobs.json --labels /tmp/labels.json --no-ask
```

Expect `canonical solutions failing a property: 0 of 40`, 8 of 9 mutants caught, `accepted_by_witnesses=19, rejected=1`, `bug: 66 runs` and 8 repair jobs. The results should match `data/votes_sample.jsonl` and `data/repair_jobs_sample.json`.

### The whole pipeline with agents

Start Claude Code in the repository (`claude`) and run the skill. Start small, and use a new work directory for each run:

```
/pbt-repair HumanEval/12 model=haiku effort=low workdir=data/runs/he12
/pbt-repair sample=10 seed=1 model=haiku effort=low workdir=data/runs/sample10
```

The skill prepares the run, generates witnesses and properties with `.claude/workflows/witnesses.js`, then runs the repair loop and prints a report. It asks you the questions the vote cannot settle. The options (`tau`, `max-iters`, `max-rounds`, `examples`, `chunk-size`, `no-ask`, ...) are listed in `.claude/skills/pbt-repair/SKILL.md`. As a rough cost, a haiku agent at low effort uses about 35-95k tokens; the 10-mutant sample took 26 agents and 10-15 minutes. Runs are written to `data/runs/`, which git ignores.

To see where a run stands or to print its report again:

```bash
uv run python -m pbt_agents.pipeline status data/runs/sample10
uv run python -m pbt_agents.pipeline report data/runs/sample10
uv run python -m pbt_agents.pipeline cost data/runs/sample10     # tokens, agents, seconds per chunk, from the saved workflow runs (writes chunk-NN/cost.json)
uv run python -m pbt_agents.pipeline stats data/runs/sample10    # rates with confidence intervals, probe errors, and the cost per mutant
```

### Running the loop by hand

The skill drives these commands. You can run the deterministic steps yourself, but the two workflows still need Claude Code:

```bash
pipe() { uv run python -m pbt_agents.pipeline "$@"; }
pipe prepare data/runs/myrun --tasks HumanEval/12      # or --ids ... | --sample N --seed S; add --source humanevalpack (and a data/runs/humanevalpack/ directory) for HumanEvalPack
C=data/runs/myrun/chunk-00
# run .claude/workflows/witnesses.js on $C/tasks.json, then:
pipe result <workflow output file> --out $C/witnesses.json

pipe test $C                    # iteration N: properties on the current programs, vote, verdict log, repair jobs; ends with a LOOP line
pipe pending $C                 # only if LOOP says "ask": inputs the vote could not settle
pipe label $C --item 0 --choice 1      # answer one (or --choice reject), then:
pipe revote $C
pipe ids $C                     # arguments for .claude/workflows/repair.js; run it, then:
pipe result <workflow output file> --out $C/iter-00/repairs.json
uv run python -m pbt_agents.repair evaluate $C/iter-00/jobs.json $C/iter-00/repairs.json \
  --mutants $C/mutants.jsonl --out $C/iter-00/scored.jsonl
pipe adopt $C                   # repairs that pass their checks and the verdict log become current
pipe test $C                    # next iteration; repeat until LOOP says pass or stuck, or the budget (--max-iters 3) runs out
pipe report data/runs/myrun
```

### Versions

| Version | Commit | What it does |
|---|---|---|
| Current | `a2584bb` and later on `main` | The repair loop, the verdict log, and witness property sets voting on outputs |
| Previous | `89be7d6` | One pass: witnesses, harness and vote, one round of repairs, scoring |

`git log --oneline` lists both. To get the current version, check out `main` (`git checkout main && git pull`). To get the previous one, use the worktree below, or `git checkout 89be7d6` for a quick look; that leaves you on a detached HEAD, and `git checkout main` returns you.

### The previous version: one pass, no repair loop

Before the repair loop and the verdict log were added in `a2584bb`, the pipeline (commit `89be7d6`) made one pass: generate the witnesses, run the properties, vote, repair once, and score the repairs. Nothing was re-tested and no verdicts carried over. There are two ways to run it.

**With the current code, one pass by hand.** The tools still work outside the loop. The vote uses the current method, so witness property sets also vote on outputs.

```bash
# witnesses.json: the saved output of .claude/workflows/witnesses.js (e.g. a chunk's witnesses.json from a run)
uv run python -m pbt_agents.harness witnesses.json --mutants data/humanevalplus_mutants.jsonl \
  --out harness.jsonl --votes-out votes.jsonl --jobs-out jobs.json --labels labels.json
# repair once: run .claude/workflows/repair.js in Claude Code with
#   {jobsPath: "jobs.json", ids, propertyIds, generatorIds}   (`pipeline ids jobs.json` prints them)
# and save its result as repairs.json, then score it:
uv run python -m pbt_agents.repair evaluate jobs.json repairs.json --mutants data/humanevalplus_mutants.jsonl --out scored.jsonl
```

Without `--no-ask`, the harness asks you in the terminal about inputs the vote cannot settle.

**The exact previous version.** Check out the commit in a separate worktree, so your working copy stays on the current version:

```bash
git worktree add ../pbt-agents-v1 89be7d6
cd ../pbt-agents-v1
uv sync
claude              # then: /pbt-repair HumanEval/12 model=haiku effort=low workdir=data/runs/v1-he12
```

Its `/pbt-repair` skill runs the one-pass flow: witnesses, harness and vote, repair the wrong tests, re-run the harness once, repair the programs, then report. The sandbox image and the private canonical file are shared, so no other setup is needed. To remove the worktree afterwards, run `git worktree remove ../pbt-agents-v1` from the main checkout.

## Docs

- [docs/MUTATE.md](docs/MUTATE.md): how the dataset of subtly incorrect HumanEval+ solutions is generated, and which mutation types it covers.
- [docs/HUMANEVALPACK.md](docs/HUMANEVALPACK.md): the second bug source (HumanEvalPack's human-written buggy solutions) and how it is kept separate from the mutants.
- [docs/SANDBOX.md](docs/SANDBOX.md): Docker-based service for running generated code safely.
- `.claude/workflows/witnesses.js`: subagent workflow that generates witness implementations, witness property sets (precondition, generator and their own properties) and one shared set of properties over a list of tasks.
- `src/pbt_agents/harness.py`: runs the shared properties as Hypothesis tests on the canonical solution and each mutant (inside the sandbox); on a failure it runs the witnesses on the failing input to help debug.
- `src/pbt_agents/vote.py`: for each failing input, property sets vote on whether the input is valid, then witness implementations (each for its own output) and witness property sets (each for every candidate output its own properties accept) vote on the intended output y*, accepted if its lead over the runner-up, as a fraction of the voters, is at least `--tau`; otherwise the user is asked; the votes are on the program inputs the failing property run actually used (its calls), and each failing run is labelled `bug` (the program returned something other than y*) `property_wrong` (every call returned y*, yet the property raised) or `generator_wrong` (the input the generator produced was already invalid). The harness runs it automatically (`--tau`, `--labels`, `--no-vote`).
- `src/pbt_agents/repair.py` + `.claude/workflows/repair.js`: a subagent repairs every program labelled `bug` (from the spec and the confirmed (input, y*) cases) and every property labelled `property_wrong` (it must accept the outputs the witnesses agreed on, still reject the real bugs, and not fail the witnesses), and every property set labelled `generator_wrong` (it generated an input most property sets' preconditions reject: its precondition and generator must reject it, stop producing such inputs, still accept valid ones and still catch the real bugs), checking each attempt in the sandbox. `repair evaluate` scores the repairs afterwards, including agreement with the canonical solution (never shown to the agent). Jobs come from `harness --jobs-out`.
- `src/pbt_agents/verdict_log.py`: the verdict log. Every verdict the vote settles (an input's consensus output, an input ruled invalid or valid, a property run ruled correct, a bug a property caught) is kept across the repair loop, and every later repair is checked against all of them: a program repair must keep every settled output, a property repair must keep rejecting the bugs it caught (so it cannot launder them), a property-set repair must keep rejecting invalid inputs and accepting valid ones.
- `.claude/skills/pbt-repair/SKILL.md` + `src/pbt_agents/pipeline.py`: run everything end to end in a Claude Code session with `/pbt-repair <mutant ids | tasks | sample>`. The skill chunks the mutants, runs the witnesses workflow, then the repair loop per chunk: `test` (properties on the current programs, vote, log, jobs) -> questions the vote cannot settle -> `repair.js` -> `repair evaluate` -> `adopt` (repairs that pass their checks, including the log, become current) -> `test` again, until no property fails, nothing can be repaired, or the iteration budget (`--max-iters`, default 3) runs out. It ends with a report.
- `src/pbt_agents/private.py`: keeps canonical solutions and mutation details in a private file outside the project, so no agent is handed them (see docs/MUTATE.md).

