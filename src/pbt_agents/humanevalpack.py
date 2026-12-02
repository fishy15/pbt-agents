"""Build the HumanEvalPack bug source: the human-written buggy solutions of `bigcode/humanevalpack` (python).

    uv run python -m pbt_agents.humanevalpack [--out data/humanevalpack_bugs.jsonl] [--workers 8]

This is a second source of buggy programs next to the generated HumanEval+ mutants (`mutate.py`). It is kept
separate from them everywhere: its own public file, its own private file (`humanevalpack_full.jsonl`), its own
ids (`HumanEval/N/pack0`) and its own run directories (see `private.SOURCES`).

Each dataset row has one `buggy_solution` next to its `canonical_solution`. A row is kept only if the canonical
solution passes the row's own tests and the buggy solution fails them (a crash counts, a timeout does not).
The public file holds only `id, task_id, prompt, entry_point, mutated_solution`; the canonical solution, the
tests and the labels that give the fix away (`bug_type`, `failure_symptoms`) go to the private file.
"""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pbt_agents import private
from pbt_agents.mutate import _program, _run

DATASET = "bigcode/humanevalpack"
SOURCE = "humanevalpack"


def build(out: Path, workers: int) -> None:
    from datasets import load_dataset

    rows = list(load_dataset(DATASET, "python", split="test"))
    for r in rows:   # the dataset calls the tasks Python/N; HumanEval/N is the name the rest of the pipeline uses
        r["task_id"] = "HumanEval/" + r["task_id"].split("/")[-1]

    with ThreadPoolExecutor(workers) as ex:
        canon = list(ex.map(lambda r: _run(_program(r, r["canonical_solution"])), rows))
        buggy = list(ex.map(lambda r: _run(_program(r, r["buggy_solution"])), rows))

    kept, dropped = [], {}
    for r, (cs, cd), (bs, bd) in zip(rows, canon, buggy):
        if cs != "ok":
            dropped[r["task_id"]] = f"canonical solution fails its own tests ({cs}: {cd})"
        elif bs == "ok":
            dropped[r["task_id"]] = "buggy solution passes the tests"
        elif bs == "timeout":
            dropped[r["task_id"]] = "buggy solution times out"
        else:
            kept.append({"id": f"{r['task_id']}/pack0", "task_id": r["task_id"], "prompt": r["prompt"],
                         "entry_point": r["entry_point"], "mutated_solution": r["buggy_solution"],
                         "canonical_solution": r["canonical_solution"], "test": r["test"],
                         "bug_type": r["bug_type"], "failure_symptoms": r["failure_symptoms"],
                         "failure_kind": bs, "failure_detail": bd})
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(r) + "\n" for r in kept))
    print(f"kept {len(kept)} of {len(rows)} tasks -> {out}")
    for t, why in dropped.items():
        print(f"  dropped {t}: {why}")
    kinds = {}
    for r in kept:
        kinds[r["failure_kind"]] = kinds.get(r["failure_kind"], 0) + 1
    print(f"  how the buggy solutions fail: {kinds}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=Path(private.public_path(SOURCE)))
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    build(a.out, a.workers)
    if private.split(a.out, SOURCE):
        print(f"canonical solutions, tests and bug labels moved to {private.full_path(SOURCE)} (agents only get the public file)")


if __name__ == "__main__":
    main()
