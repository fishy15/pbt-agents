# HumanEvalPack bug source

Besides the generated HumanEval+ mutants (`docs/MUTATE.md`), the pipeline can be run on the human-written buggy
solutions of [bigcode/humanevalpack](https://huggingface.co/datasets/bigcode/humanevalpack) (python, 164 tasks, one
`buggy_solution` each). Each source is kept completely separate from the other, so results and test cases can be
analysed for one set only.

| | humanevalplus (default) | humanevalpack |
|---|---|---|
| build | `python -m pbt_agents.mutate` | `python -m pbt_agents.humanevalpack` |
| public file (what agents see) | `data/humanevalplus_mutants.jsonl` | `data/humanevalpack_bugs.jsonl` |
| private file (answer key) | `~/.cache/pbt-agents/mutants_full.jsonl` | `~/.cache/pbt-agents/humanevalpack_full.jsonl` |
| program ids | `HumanEval/N/mutK` | `HumanEval/N/packK` |
| run directories | `data/runs/NAME` | `data/runs/humanevalpack/NAME` |

The build keeps a row only if the canonical solution passes the row's own tests and the buggy solution fails them
(a crash counts, a timeout does not): 161 of 164 tasks (HumanEval/10, /156 and /160 time out). The private file also holds
the tests and the labels that give the fix away (`bug_type`, `failure_symptoms`); the agents never get them.

The source of a program is read from its id, so `harness`, `vote` and `repair evaluate` automatically use the matching
canonical solutions. `pipeline prepare RUN --source humanevalpack ...` writes `"source"` into `RUN/plan.json`, refuses
to mix sources in one selection or one work directory, and `pipeline stats` / `report` print `source: ...` (and put it
in the `--json` output). Runs made before sources existed count as humanevalplus.

Scores. The held-out score is the same for both sources: a program repair counts as `repaired` if it fixes every confirmed
case and agrees with the canonical solution on the property sets' inputs. For HumanEvalPack, `repair evaluate` also records
`dataset_tests_pass` (does the repair pass the benchmark's own `check` tests; these are the original HumanEval tests, weaker
than HumanEval+'s) and `stats` reports its rate.
