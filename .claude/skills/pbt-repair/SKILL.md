---
name: pbt-repair
description: Run the whole pbt-agents pipeline end to end on a set of buggy programs (HumanEval+ mutants or HumanEvalPack's human-written bugs) - generate witnesses and property-based tests, then run the repair loop (test, vote on failing inputs, repair what the vote found wrong - programs, properties, property sets - under the verdict log, adopt, retest) and score the repairs. Use when the user asks to run the pipeline, the repair process, the repair loop, or "the whole system" on some mutants (ids, tasks, a file of ids, or a random sample).
---

# pbt-repair: mutants -> tests -> (test -> vote -> repair -> adopt)* -> report

You drive the pipeline. CLI steps are deterministic: run them, read the output, do not improvise. The two LLM stages are the workflows `.claude/workflows/witnesses.js` and `.claude/workflows/repair.js` (the user invoking this skill is their opt-in to use the Workflow tool). You are also the human-in-the-loop front end: you ask the user the questions the vote cannot settle.

## Arguments

The argument line is a selection plus optional `key=value` options, e.g.
`/pbt-repair HumanEval/0/mut0 HumanEval/12/mut1 tau=0.7 model=haiku effort=low`.

Selection (what to run on), one of: mutant ids (`HumanEval/0/mut0 ...`), whole tasks (`HumanEval/0 HumanEval/12`), `ids-file=PATH`, or `sample=N` (optionally `seed=S`). If unclear, ask.

Options (all optional; an option given here is used as is and not asked about again in step 1):

| Option | Default | Used for |
|---|---|---|
| `tau` | 0.5 | required vote margin, (votes for the top output - votes for the runner-up) / voters, where witness implementations and witness property sets both vote (`test --tau`, `revote --tau`); 0 accepts the plurality, higher asks the user more often |
| `max-iters` | 3 | repair budget: loop iterations per chunk (`test --max-iters`) |
| `model`, `effort` | ask (suggest `haiku`/`low`) | every workflow agent (`args.model` / `args.effort`) |
| `max-rounds` | 4 | check-and-revise rounds per repair agent (`args.maxRounds` of `repair.js`) |
| `examples` | 200 | Hypothesis examples per property (`test --examples`) |
| `chunk-size` | 20 | tasks per chunk (`prepare --chunk-size`) |
| `source` | `humanevalplus` | bug source: `humanevalplus` (generated mutants) or `humanevalpack` (HumanEvalPack's human-written bugs); `prepare --source`. A run holds one source; with `source=humanevalpack` the default workdir is `data/runs/humanevalpack/<name>` |
| `workdir` | `data/runs/<name>` | where the run lives |
| `pilot` | on if more than 3 chunks | `pilot=yes` runs only the first chunk, `pilot=no` runs all |
| `test-repair` | yes | `test-repair=no` leaves wrong properties / property sets alone (drop `propertyIds` / `generatorIds` from the repair workflow args) |
| `no-ask` | no | `no-ask=yes` never asks the user about undecided inputs; they stay unresolved |

If an option is not in the list or its value makes no sense, say so and ask instead of guessing. State the final values of all options in your plan message in step 1.

All commands run from the project root. `PIPE` below means `uv run python -m pbt_agents.pipeline`.

## Rules (they protect the experiment)

- Never read, list, grep or cat the private canonical file (`~/.cache/pbt-agents/`), the Hugging Face cache, or any `evalplus` package, and never hand their contents to a subagent. Only the CLI tools read the canonical solutions. This applies to you too.
- Run generated code only through the sandbox (the CLI tools and workflows do that). If a command exits with code 125 or says "sandbox unavailable", stop and tell the user to start Docker / build the image (`docker build -t pbt-sandbox docker/sandbox`); do not run code locally instead.
- Do not edit mutants, witnesses, properties, repairs, `current/` or `verdict_log.json` by hand to make numbers look better. Report what the tools say.
- The witnesses (`witnesses.json`) never change inside the loop: they are the reference the loop is checked against. Only `adopt` changes what is under test (`current/`).

## 0. Preflight

- `docker info >/dev/null 2>&1 && docker image inspect pbt-sandbox >/dev/null 2>&1` must succeed.
- The source's public file must exist and hold no canonical solutions: `data/humanevalplus_mutants.jsonl` (tell the user to run `uv run python -m pbt_agents.mutate` if missing) or, for `source=humanevalpack`, `data/humanevalpack_bugs.jsonl` (`uv run python -m pbt_agents.humanevalpack`). If `prepare` below complains that it still holds canonical solutions, run `uv run python -m pbt_agents.private split --source <source>`.
- Run `uv run python -m pbt_agents.private status` (it prints only whether the private file is there, never its content; do not `ls` or open the private path yourself, the permission rules block it). If missing, tell the user the held-out scoring and canonical sanity checks will be skipped and ask whether to continue.

## 1. Plan and get approval

Pick a work directory that is new for this run: `workdir=` if given, otherwise `data/runs/<short-descriptive-name>-<today's date>` (check with `ls data/runs` that it does not exist). One directory holds one run: its chunk directories contain that run's results, so never reuse a name for a different selection. If the directory already exists, run `PIPE status RUN` and offer to resume it; `prepare` itself refuses to overwrite a different selection (and does nothing for an identical one). Use `--force` only if the user says to throw the old run away.

```
PIPE prepare RUN [--source humanevalplus|humanevalpack] --ids ... | --tasks ... | --ids-file F | --sample N [--seed S] [--chunk-size K]
```

It prints the mutants, tasks, chunks and an upper bound on agents. Then ask the user (AskUserQuestion), in one call, only about options they did not already give:
- model for the LLM stages: inherit this session's model, or `haiku` at `low` effort to cut cost (measured: one haiku/low agent used roughly 35-40k tokens);
- chunk size, if more than one chunk;
- whether to run on the whole plan or only the first chunk as a pilot (recommend a pilot when there are more than ~3 chunks).

Say the agent counts before starting: the witnesses workflow once per chunk, then one repair agent per job per loop iteration, for up to `max-iters` iterations. A workflow is limited to 1000 agents and the session's "Dynamic workflow size" setting may need raising for large runs. Chunks run one after another, never in parallel.

## 2. For each chunk `C=RUN/chunk-NN` (use `PIPE status RUN` to see where it stands and resume)

### 2a. Witnesses and properties (once per chunk)
Read `C/tasks.json` and run the Workflow tool with `scriptPath` `.claude/workflows/witnesses.js` and `args` `{tasks: <that list>, model?, effort?}` (the `model` / `effort` options). When it completes, the notification names an `output-file`; save the return value with:
```
PIPE result <output-file> --out C/witnesses.json
```
(Use the output file, never the text in the notification: that text is HTML-escaped.) If agents returned nothing for a task, the harness will skip it with a warning; note which tasks. Mention any cross-check problems (crashes, disagreements, property-set properties that fail on implementations).

### 2b. The repair loop

Repeat until a `LOOP` line says the chunk is done (`pass`, `stuck`, or budget reached):

1. **Test.** `PIPE test C [--tau T] [--examples N] [--max-iters K]`. It runs the current shared properties on the current programs (and the canonical solution as a sanity check) in the sandbox, votes on every failing input, records the verdicts in `C/verdict_log.json`, writes repair jobs that carry the log, and ends with a `LOOP iter-NN: <state>` line. Read the summary: canonical solutions failing a property (should be 0; if not, say which and why it matters), errors, uncaught programs, the vote summary (`bug`, `property_wrong`, `generator_wrong`, `dismissed`, `unresolved`, `probe_error`) and the log growth.
   - `pass`: no property fails on any program. The chunk is done.
   - `stuck`: programs still fail but nothing can be repaired (only unresolved, probe_error or dismissed runs). The chunk is done; report why.
   - `ask`: go to step 2.
   - `repair`: go to step 3.
   - `budget reached`: the chunk is done; report what is still failing.
2. **Human questions** (state `ask`). `PIPE pending C` lists inputs where the vote was not decisive. If `no-ask` is set, skip this step; those runs stay unresolved and the state after `revote` decides what happens next. Otherwise ask the user (AskUserQuestion, up to 4 questions per call): show the task spec briefly, the input, and one option per candidate output ("(witnesses a, b; property sets x, y)", or "(only the program under test)" when no witness produced it), plus an "invalid input" option. For each answer: `PIPE label C --item N --choice K` (or `--choice reject`). If there are more than ~20, say so and ask whether to answer them, skip them, or lower `tau`. Then `PIPE revote C --tau T` (the same tau), which redoes the vote, the log and the jobs for this iteration and prints a new `LOOP` line.
3. **Repair** (state `repair`). `PIPE ids C` prints `{jobsPath, ids, propertyIds, generatorIds}`. Run the Workflow `.claude/workflows/repair.js` once with `{jobsPath, ids, propertyIds, generatorIds, maxRounds?, model?, effort?}` (programs, properties and property sets are repaired in the same round; with `test-repair=no` pass only `ids`). Each agent sees the verdict log of its task through `repair show` and is checked against it by `repair check`. Save with `PIPE result <output-file> --out <iter dir>/repairs.json` (the iter dir is the directory of `jobsPath`), then score:
   ```
   uv run python -m pbt_agents.repair evaluate <iter dir>/jobs.json <iter dir>/repairs.json --mutants C/mutants.jsonl --out <iter dir>/scored.jsonl
   ```
4. **Adopt.** `PIPE adopt C` makes every repair that passed its own checks current (confirmed cases, regressions and the verdict log; never the held-out canonical comparison) and closes the iteration. It lists repairs it did not adopt and why (e.g. "breaks 3 settled verdict(s)"). If it says `stuck` (nothing adopted), the chunk is done; otherwise go back to step 1. A repair often exposes a new failure (e.g. a fixed program now shows that a property was wrong); the next `test` judges it the same way.

## 3. Report

```
PIPE cost RUN
PIPE report RUN
```
`cost` reads the workflow runs Claude Code saved for this project (`~/.claude/projects/<project>/<session>/workflows/wf_*.json`), matches each to its chunk, and writes `chunk-NN/cost.json` (tokens, agents and seconds, in total and per workflow); `pipeline stats RUN` then includes them and the tokens per mutant. It counts only workflow agents, not this session's own tokens. If the run spanned other projects' session folders, pass `--sessions DIR`. Then tell the user, in plain words: how many mutants were confirmed buggy; how many were repaired and in which iteration; how many pass every property at the end; for the adopted program repairs, the held-out canonical verdict (`repaired`: agrees with the canonical solution; `plausible_only`: passes its checks but differs from the canonical solution elsewhere; `failed`); which properties and property sets were repaired and what changed; which repairs were not adopted and why (especially verdict-log violations, which are blocked laundering or regressions); how the loop ended (pass, stuck, budget); the verdict-log size; the cost (tokens, agents and seconds from `cost`, per stage); and where the files are. Be candid about limits: `repaired` is measured on generated inputs, and a mutant no property catches is never repaired.
