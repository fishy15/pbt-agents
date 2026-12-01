"""File plumbing for the end-to-end `pbt-repair` skill (`.claude/skills/pbt-repair/SKILL.md`).

A run lives in a work directory, split into chunks of tasks so that a crash or a bad task costs one
chunk and finished chunks are never redone:

    RUN/plan.json
    RUN/chunk-00/{mutants.jsonl, tasks.json,                    # prepare
                  witnesses.json,                               # witnesses workflow (saved with `result`)
                  harness.jsonl, votes.jsonl, jobs.json, labels.json,   # harness (with the vote)
                  repairs.tests.json, scored.tests.jsonl,       # repair workflow on properties / property sets
                  repairs.json, scored.jsonl}                   # repair workflow on programs

    uv run python -m pbt_agents.pipeline prepare RUN [--ids ID... | --ids-file F | --tasks T... | --sample N] [--chunk-size 20]
    uv run python -m pbt_agents.pipeline status  RUN
    uv run python -m pbt_agents.pipeline result  WORKFLOW_OUTPUT_FILE --out FILE   # save a workflow's return value
    uv run python -m pbt_agents.pipeline ids     JOBS.json                          # ids to hand to the repair workflow
    uv run python -m pbt_agents.pipeline pending CHUNK_DIR                          # inputs a human must decide
    uv run python -m pbt_agents.pipeline label   CHUNK_DIR --item N --choice K|reject  # answer one of them
    uv run python -m pbt_agents.pipeline revote  CHUNK_DIR [--tau 0.5]              # redo vote + jobs after labelling
    uv run python -m pbt_agents.pipeline apply-tests CHUNK_DIR                      # adopt repaired properties / property sets
    uv run python -m pbt_agents.pipeline report  RUN                                # summary over all chunks
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

PUBLIC = "data/humanevalplus_mutants.jsonl"
WITNESS_BATCH, WITNESS_AGENTS_PER_BATCH = 5, 8   # witnesses.js defaults: 3 implementers + 3 property sets + 1 properties + 1 cross-check


def _jsonl(path) -> list[dict]:
    return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]


def _write_jsonl(path, rows) -> None:
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows))


def _chunks(run: Path) -> list[Path]:
    return sorted(p for p in run.glob("chunk-*") if p.is_dir())


# --------------------------------------------------------------------------- prepare

def prepare(a) -> None:
    rows = _jsonl(a.mutants)
    if rows and "canonical_solution" in rows[0]:
        sys.exit(f"{a.mutants} still holds canonical solutions: run `uv run python -m pbt_agents.private split` first")
    ids = set(a.ids or [])
    if a.ids_file:
        ids |= set(Path(a.ids_file).read_text().split())
    sel = rows
    if ids or a.tasks:
        sel = [r for r in rows if r["id"] in ids or r["task_id"] in set(a.tasks or [])]
        missing = ids - {r["id"] for r in rows}
        if missing:
            print(f"warning: unknown mutant ids ignored: {', '.join(sorted(missing)[:10])}", file=sys.stderr)
    if a.sample and a.sample < len(sel):
        sel = random.Random(a.seed).sample(sel, a.sample)
    if not sel:
        sys.exit("no mutants selected")
    by_task = defaultdict(list)
    for r in sel:
        by_task[r["task_id"]].append(r)
    tids = sorted(by_task, key=lambda t: (len(t), t))
    run = Path(a.run)
    chosen = sorted(r["id"] for r in sel)
    if (run / "plan.json").exists():
        old = json.loads((run / "plan.json").read_text())
        if old.get("mutant_ids") == chosen and old.get("chunk_size") == a.chunk_size:
            print(f"{run} already holds exactly this selection: nothing changed, resume with `status`")
            return
        if not a.force:
            sys.exit(f"{run} already holds a different run ({len(old.get('mutant_ids', []))} mutants). Use another work directory, "
                     f"or pass --force to delete its chunks and start over.")
        import shutil
        for d in _chunks(run):
            shutil.rmtree(d)
    plan = []
    for k in range(0, len(tids), a.chunk_size):
        part = tids[k:k + a.chunk_size]
        d = run / f"chunk-{k // a.chunk_size:02d}"
        d.mkdir(parents=True, exist_ok=True)
        ms = [m for t in part for m in by_task[t]]
        _write_jsonl(d / "mutants.jsonl", ms)
        (d / "tasks.json").write_text(json.dumps([{"id": t, "prompt": by_task[t][0]["prompt"], "entry_point": by_task[t][0]["entry_point"]} for t in part]))
        plan.append({"chunk": d.name, "tasks": len(part), "mutants": len(ms)})
    (run / "plan.json").write_text(json.dumps({"mutant_ids": chosen, "chunk_size": a.chunk_size, "chunks": plan}, indent=1))
    n_t, n_m = len(tids), len(sel)
    wit = sum(-(-c["tasks"] // WITNESS_BATCH) * WITNESS_AGENTS_PER_BATCH for c in plan)
    print(f"{n_m} mutants over {n_t} tasks -> {len(plan)} chunks of up to {a.chunk_size} tasks in {run}/")
    for c in plan:
        print(f"  {c['chunk']}: {c['tasks']} tasks, {c['mutants']} mutants")
    print(f"agents (upper bound): witnesses workflow {wit}; repair workflow at most {n_m} program agents "
          f"plus one per wrong property / property set (usually few)")


# --------------------------------------------------------------------------- status

STAGES = [("witnesses.json", "witnesses workflow"), ("votes.jsonl", "harness + vote"), ("jobs.json", "repair jobs"),
          ("scored.tests.jsonl", "repair tests (only if there were test jobs)"), ("scored.jsonl", "repair programs")]


def status(a) -> None:
    for d in _chunks(Path(a.run)):
        have = [f for f, _ in STAGES if (d / f).exists()]
        test_jobs = False
        if (d / "jobs.json").exists():
            j = json.loads((d / "jobs.json").read_text())
            test_jobs = bool(j.get("property_jobs") or j.get("generator_jobs"))
        todo = [(f, n) for f, n in STAGES if not (d / f).exists() and (f != "scored.tests.jsonl" or test_jobs)]
        nxt = todo[0][1] if todo else "done"
        pend = len(pending_items(d)) if (d / "votes.jsonl").exists() else 0
        print(f"{d.name}: have {', '.join(have) or 'nothing'}; next: {nxt}" + (f"; {pend} inputs await a human answer" if pend else ""))


# --------------------------------------------------------------------------- workflow results / job ids

def result(a) -> None:
    d = json.loads(Path(a.file).read_text())
    if "result" not in d or d["result"] is None:
        sys.exit(f"{a.file} has no result (logs: {d.get('logs')})")
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(d["result"], indent=1))
    print(f"saved {len(d['result'])} results -> {a.out}")


def ids(a) -> None:
    j = json.loads(Path(a.jobs).read_text())
    print(json.dumps({"ids": [x["id"] for x in j["jobs"]], "propertyIds": [x["id"] for x in j.get("property_jobs", [])],
                      "generatorIds": [x["id"] for x in j.get("generator_jobs", [])]}))


# --------------------------------------------------------------------------- human answers

def pending_items(d: Path) -> list[dict]:
    mut = {m["task_id"]: m["prompt"] for m in _jsonl(d / "mutants.jsonl")}
    recs = [r for r in _jsonl(d / "votes.jsonl") if r.get("type", "call") == "call" and r["decision"] == "pending"]
    out = []
    for r in sorted(recs, key=lambda r: (r["task_id"], r["input_repr"])):
        out.append({"item": len(out), "task_id": r["task_id"], "prompt": mut.get(r["task_id"], ""), "input": r["input_repr"],
                    "options": [{"choice": i, "output": k, "witnesses": v} for i, (k, v) in enumerate(r["witness_outputs"].items())],
                    "program_outputs": {c: v["output"] for c, v in r.get("verdicts", {}).items()}})
    return out


def pending(a) -> None:
    items = pending_items(Path(a.chunk))
    print(json.dumps(items, indent=1) if items else "[]")


def label(a) -> None:
    from pbt_agents import vote as V
    d = Path(a.chunk)
    items = pending_items(d)
    if not 0 <= a.item < len(items):
        sys.exit(f"no pending item {a.item} ({len(items)} pending)")
    it = items[a.item]
    lp = d / "labels.json"
    labels = json.loads(lp.read_text()) if lp.exists() else {}
    if a.choice == "reject":
        labels[V._key(it["task_id"], it["input"])] = {"reject": True}
    else:
        opt = next((o for o in it["options"] if str(o["choice"]) == a.choice), None)
        if opt is None:
            sys.exit(f"choice must be one of {[o['choice'] for o in it['options']]} or 'reject'")
        labels[V._key(it["task_id"], it["input"])] = {"y_star": opt["output"]}
    lp.write_text(json.dumps(labels, indent=1))
    print(f"saved answer for {it['task_id']} {it['input'][:80]}")


def revote(a) -> None:
    from pbt_agents import repair as R
    from pbt_agents import vote as V
    d = Path(a.chunk)
    tasks = json.loads((d / "witnesses.json").read_text())
    rows, mutants = _jsonl(d / "harness.jsonl"), _jsonl(d / "mutants.jsonl")
    lp = d / "labels.json"
    labels = json.loads(lp.read_text()) if lp.exists() else {}
    recs = V.vote(tasks, rows, mutants, a.tau, labels, interactive=False)
    _write_jsonl(d / "votes.jsonl", recs)
    jobs = R.make_jobs(tasks, recs, mutants)
    (d / "jobs.json").write_text(json.dumps(jobs, indent=1))
    print(V.summarize(recs))
    print(f"repair jobs: {len(jobs['jobs'])} programs, {len(jobs['property_jobs'])} properties, {len(jobs['generator_jobs'])} property sets")


# --------------------------------------------------------------------------- adopt test repairs

def apply_tests(a) -> None:
    """Replace the properties / property sets that were repaired and pass their own checks (never uses the held-out canonical)."""
    d = Path(a.chunk)
    sc = d / "scored.tests.jsonl"
    if not sc.exists():
        sys.exit(f"{sc} not found: run `repair evaluate` on the test repairs first")
    jobs = json.loads((d / "jobs.json").read_text())
    pj = {j["id"]: j for j in jobs.get("property_jobs", [])}
    gj = {j["id"]: j for j in jobs.get("generator_jobs", [])}
    tasks = json.loads((d / "witnesses.json").read_text())
    (d / "witnesses.v1.json").write_text(json.dumps(tasks, indent=1)) if not (d / "witnesses.v1.json").exists() else None
    tm = {t["id"]: t for t in tasks}
    applied = []
    for r in _jsonl(sc):
        if not r.get("checks_pass"):
            continue
        t = tm[r["task_id"]]
        if r["id"] in pj:
            for p in t["properties"]:
                if p["name"] == pj[r["id"]]["property"]:
                    p["code"] = r["code"]; applied.append(r["id"])
        elif r["id"] in gj:
            for ps in t["propertySets"]:
                if ps["name"] == gj[r["id"]]["propset"]:
                    ps["precondition"] = ps["generator"] = r["code"]; applied.append(r["id"])
    (d / "witnesses.json").write_text(json.dumps(tasks, indent=1))
    print(f"applied {len(applied)} repaired tests: {', '.join(applied) or 'none'} (original kept in witnesses.v1.json)")


# --------------------------------------------------------------------------- report

def report(a) -> None:
    run = Path(a.run)
    runs, progs, tests = defaultdict(int), [], []
    n_mut = 0
    for d in _chunks(run):
        n_mut += len(_jsonl(d / "mutants.jsonl"))
        if (d / "votes.jsonl").exists():
            for r in _jsonl(d / "votes.jsonl"):
                if r.get("type") == "row":
                    runs[r["verdict"]] += 1
        for name, bucket in (("scored.jsonl", progs), ("scored.tests.jsonl", tests)):
            if (d / name).exists():
                bucket += [{**r, "chunk": d.name} for r in _jsonl(d / name)]
    print(f"# pbt-repair report for {run}\n\nmutants selected: {n_mut}")
    print("failing property runs by verdict: " + (", ".join(f"{k}={v}" for k, v in sorted(runs.items())) or "none"))

    def table(title, rs):
        if not rs:
            return
        by = defaultdict(list)
        for r in rs:
            by[r["verdict"]].append(r)
        print(f"\n## {title}: " + ", ".join(f"{k}={len(v)}" for k, v in sorted(by.items())))
        for k in ("failed", "plausible_only", "invalid"):
            for r in by.get(k, []):
                extra = ""
                if r.get("canonical_mismatches"):
                    extra = f" (differs from the canonical solution on {r['canonical_mismatches'][0]['input'][:80]})"
                print(f"- {k}: {r['id']}{extra}  {r.get('notes', '')[:160]}")
    table("program repairs", progs)
    table("test repairs (properties and property sets)", tests)
    print(f"\nfiles: {run}/chunk-*/ (votes.jsonl, jobs.json, scored.jsonl, scored.tests.jsonl)")


# --------------------------------------------------------------------------- CLI

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="select mutants and split them into chunks of tasks")
    p.add_argument("run"); p.add_argument("--mutants", default=PUBLIC)
    p.add_argument("--ids", nargs="*"); p.add_argument("--ids-file"); p.add_argument("--tasks", nargs="*", help="all mutants of these task ids")
    p.add_argument("--sample", type=int, help="random sample of this many of the selected mutants"); p.add_argument("--seed", type=int, default=0)
    p.add_argument("--chunk-size", type=int, default=20, help="tasks per chunk")
    p.add_argument("--force", action="store_true", help="replace a different run already in this directory (deletes its chunks)")
    p = sub.add_parser("status"); p.add_argument("run")
    p = sub.add_parser("result", help="save the return value of a finished workflow (its task output file)")
    p.add_argument("file"); p.add_argument("--out", required=True)
    p = sub.add_parser("ids"); p.add_argument("jobs")
    p = sub.add_parser("pending"); p.add_argument("chunk")
    p = sub.add_parser("label"); p.add_argument("chunk"); p.add_argument("--item", type=int, required=True)
    p.add_argument("--choice", required=True, help="the option number, or 'reject' if the input is invalid")
    p = sub.add_parser("revote"); p.add_argument("chunk"); p.add_argument("--tau", type=float, default=0.5)
    p = sub.add_parser("apply-tests"); p.add_argument("chunk")
    p = sub.add_parser("report"); p.add_argument("run")
    a = ap.parse_args()
    {"prepare": prepare, "status": status, "result": result, "ids": ids, "pending": pending, "label": label,
     "revote": revote, "apply-tests": apply_tests, "report": report}[a.cmd](a)


if __name__ == "__main__":
    main()
