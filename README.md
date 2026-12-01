# pbt-agents

AI Disclosure: Most of the code and documentation in this repository was AI-generated with some human review.

## Docs

- [docs/MUTATE.md](docs/MUTATE.md): how the dataset of subtly incorrect HumanEval+ solutions is generated, and which mutation types it covers.
- [docs/SANDBOX.md](docs/SANDBOX.md): Docker-based service for running generated code safely.
- `.claude/workflows/witnesses.js`: subagent workflow that generates witness implementations, witness property sets and one shared set of properties over a list of tasks.
- `src/pbt_agents/harness.py`: runs the shared properties as Hypothesis tests on the canonical solution and each mutant (inside the sandbox); on a failure it runs the witnesses on the failing input to help debug.
- `src/pbt_agents/vote.py`: for each failing input, property sets vote on whether the input is valid, witnesses vote on the intended output y* (accepted if the top output leads the runner-up by `--tau`), and otherwise the user is asked; the votes are on the program inputs the failing property run actually used (its calls), and each failing run is labelled `bug` (the program returned something other than y*) `property_wrong` (every call returned y*, yet the property raised) or `generator_wrong` (the input the generator produced was already invalid). The harness runs it automatically (`--tau`, `--labels`, `--no-vote`).
- `src/pbt_agents/repair.py` + `.claude/workflows/repair.js`: a subagent repairs every program labelled `bug` (from the spec and the confirmed (input, y*) cases) and every property labelled `property_wrong` (it must accept the outputs the witnesses agreed on, still reject the real bugs, and not fail the witnesses), and every property set labelled `generator_wrong` (it generated an input most property sets' preconditions reject: its precondition and generator must reject it, stop producing such inputs, still accept valid ones and still catch the real bugs), checking each attempt in the sandbox. `repair evaluate` scores the repairs afterwards, including agreement with the canonical solution (never shown to the agent). Jobs come from `harness --jobs-out`.
- `.claude/skills/pbt-repair/SKILL.md` + `src/pbt_agents/pipeline.py`: run everything end to end in a Claude Code session with `/pbt-repair <mutant ids | tasks | sample>`. The skill chunks the mutants, runs the two workflows and the CLI steps, asks you the questions the vote cannot settle, repairs the tests before the programs, and prints a report.
- `src/pbt_agents/private.py`: keeps canonical solutions and mutation details in a private file outside the project, so no agent is handed them (see docs/MUTATE.md).
