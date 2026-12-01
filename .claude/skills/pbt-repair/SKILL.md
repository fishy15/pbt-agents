---
name: pbt-repair
description: Run the whole pbt-agents pipeline end to end on a set of buggy HumanEval+ mutants - generate witnesses and property-based tests, run them, vote on failing inputs, then repair what the vote found wrong (programs, properties, property sets) and score the repairs. Use when the user asks to run the pipeline, the repair process, or "the whole system" on some mutants (ids, tasks, a file of ids, or a random sample).
---

# pbt-repair: mutants -> tests -> vote -> repair -> report

You drive the pipeline. CLI steps are deterministic: run them, read the output, do not improvise. The two LLM stages are the workflows `.claude/workflows/witnesses.js` and `.claude/workflows/repair.js` (the user invoking this skill is their opt-in to use the Workflow tool). You are also the human-in-the-loop front end: you ask the user the questions the vote cannot settle.

## Arguments

The argument line is a selection plus optional `key=value` options, e.g.
`/pbt-repair HumanEval/0/mut0 HumanEval/12/mut1 tau=0.7 model=haiku effort=low`.

Selection (what to run on), one of: mutant ids (`HumanEval/0/mut0 ...`), whole tasks (`HumanEval/0 HumanEval/12`), `ids-file=PATH`, or `sample=N` (optionally `seed=S`). If unclear, ask.

Options (all optional; an option given here is used as is and not asked about again in step 1):

| Option | Default | Used for |
|---|---|---|
| `tau` | 0.5 | how far the top witness output must lead the runner-up (`harness --tau`, `revote --tau`); 0 accepts the plurality, higher asks the user more often |
| `model`, `effort` | ask (suggest `haiku`/`low`) | every workflow agent (`args.model` / `args.effort`) |
| `max-rounds` | 4 | check-and-revise rounds per repair agent (`args.maxRounds` of `repair.js`) |
| `examples` | 200 | Hypothesis examples per property (`harness --examples`) |
| `chunk-size` | 20 | tasks per chunk (`prepare --chunk-size`) |
| `workdir` | `data/runs/<name>` | where the run lives |
| `pilot` | on if more than 3 chunks | `pilot=yes` runs only the first chunk, `pilot=no` runs all |
| `test-repair` | yes | `test-repair=no` skips step 2d (repairing wrong properties / property sets) |
| `no-ask` | no | `no-ask=yes` never asks the user about undecided inputs; they stay unresolved |

If an option is not in the list or its value makes no sense, say so and ask instead of guessing. State the final values of all options in your plan message in step 1.

All commands run from the project root. `PIPE` below means `uv run python -m pbt_agents.pipeline`.

## Rules (they protect the experiment)

- Never read, list, grep or cat the private canonical file (`~/.cache/pbt-agents/`), the Hugging Face cache, or any `evalplus` package, and never hand their contents to a subagent. Only the CLI tools read the canonical solutions. This applies to you too.
- Run generated code only through the sandbox (the CLI tools and workflows do that). If a command exits with code 125 or says "sandbox unavailable", stop and tell the user to start Docker / build the image (`docker build -t pbt-sandbox docker/sandbox`); do not run code locally instead.
- Do not edit mutants, witnesses, properties or repairs by hand to make numbers look better. Report what the tools say.

## 0. Preflight

- `docker info >/dev/null 2>&1 && docker image inspect pbt-sandbox >/dev/null 2>&1` must succeed.
- `data/humanevalplus_mutants.jsonl` must exist and hold no canonical solutions. If it does not exist, tell the user to run `uv run python -m pbt_agents.mutate`. If `prepare` below complains that it still holds canonical solutions, run `uv run python -m pbt_agents.private split`.
- Run `uv run python -m pbt_agents.private status` (it prints only whether the private file is there, never its content; do not `ls` or open the private path yourself, the permission rules block it). If missing, tell the user the held-out scoring and canonical sanity checks will be skipped and ask whether to continue.

## 1. Plan and get approval

Pick a work directory that is new for this run: `workdir=` if given, otherwise `data/runs/<short-descriptive-name>-<today's date>` (check with `ls data/runs` that it does not exist). One directory holds one run: its chunk directories contain that run's results, so never reuse a name for a different selection. If the directory already exists, run `PIPE status RUN` and offer to resume it; `prepare` itself refuses to overwrite a different selection (and does nothing for an identical one). Use `--force` only if the user says to throw the old run away.

```
PIPE prepare RUN --ids ... | --tasks ... | --ids-file F | --sample N [--seed S] [--chunk-size K]
```

It prints the mutants, tasks, chunks and an upper bound on agents. Then ask the user (AskUserQuestion), in one call, only about options they did not already give:
- model for the LLM stages: inherit this session's model, or `haiku` at `low` effort to cut cost (measured: one haiku/low repair agent used roughly 33k tokens; witnesses cost was not measured);
- chunk size, if more than one chunk;
- whether to run on the whole plan or only the first chunk as a pilot (recommend a pilot when there are more than ~3 chunks).

Say the agent counts before starting. A workflow is limited to 1000 agents and the session's "Dynamic workflow size" setting may need raising for large runs. Chunks run one after another, never in parallel.

## 2. For each chunk `C=RUN/chunk-NN` (skip stages whose file exists; use `PIPE status RUN`)

### 2a. Witnesses and properties
Read `C/tasks.json` and run the Workflow tool with `scriptPath` `.claude/workflows/witnesses.js` and `args` `{tasks: <that list>, model?, effort?}` (the `model` / `effort` options). When it completes, the notification names an `output-file`; save the return value with:
```
PIPE result <output-file> --out C/witnesses.json
```
(Use the output file, never the text in the notification: that text is HTML-escaped.) If agents returned nothing for a task, the harness will skip it with a warning; note which tasks.

### 2b. Run the properties and vote
```
uv run python -m pbt_agents.harness C/witnesses.json --mutants C/mutants.jsonl --out C/harness.jsonl \
  --votes-out C/votes.jsonl --jobs-out C/jobs.json --labels C/labels.json --no-ask [--tau T] [--examples N]
```
Read the summary: canonical solutions failing a property (should be 0; if not, say which and why it matters), errors, uncaught mutants, and the vote summary (`bug`, `property_wrong`, `generator_wrong`, `dismissed`, `unresolved`).

### 2c. Human questions
`PIPE pending C` lists inputs where the witnesses were not decisive. If it is not `[]` (and `no-ask` is not set), ask the user (AskUserQuestion, up to 4 questions per call): show the task spec briefly, the input, and one option per witness output ("(witnesses a, b)"), plus an "invalid input" option. For each answer: `PIPE label C --item N --choice K` (or `--choice reject`). If there are more than ~20, say so and ask whether to answer them, skip them (they stay unresolved, which means no repair for those), or rerun with a lower `--tau`. After labelling: `PIPE revote C --tau T` (the same tau as in 2b), which redoes the vote and the repair jobs.

### 2d. Repair the tests first
`PIPE ids C/jobs.json` prints `{ids, propertyIds, generatorIds}`. If `propertyIds` or `generatorIds` is non-empty, wrong tests are contaminating the verdicts, so fix them before the programs:
1. Workflow `.claude/workflows/repair.js` with args `{jobsPath: "C/jobs.json", propertyIds, generatorIds, maxRounds?, model?, effort?}` (no `ids`). Skip this whole step if `test-repair=no`. Save with `PIPE result <output-file> --out C/repairs.tests.json`.
2. `uv run python -m pbt_agents.repair evaluate C/jobs.json C/repairs.tests.json --mutants C/mutants.jsonl --out C/scored.tests.jsonl`
3. `PIPE apply-tests C` (adopts only repairs that pass their own checks) and rerun 2b (same command; saved labels are reused) and 2c. One round only: if test jobs remain afterwards, report them, do not loop.

### 2e. Repair the programs
`PIPE ids C/jobs.json` again; use `ids`. If empty, say so (nothing confirmed buggy) and move on. Otherwise run `repair.js` with `{jobsPath: "C/jobs.json", ids, maxRounds?, model?, effort?}`, save with `PIPE result <output-file> --out C/repairs.json`, then:
```
uv run python -m pbt_agents.repair evaluate C/jobs.json C/repairs.json --mutants C/mutants.jsonl --out C/scored.jsonl
```

## 3. Report

```
PIPE report RUN
```
Then tell the user, in plain words: how many mutants were confirmed buggy; how many programs were `repaired` (fixes every confirmed case and agrees with the canonical solution), `plausible_only` (fixes the confirmed cases but differs from the canonical solution elsewhere) and `failed`; which properties and property sets were repaired and what changed; what stayed unresolved (skipped questions, tasks with no tests, uncaught mutants); and where the files are. Be candid about limits: `repaired` is measured on generated inputs, and a mutant no property catches is never repaired.
