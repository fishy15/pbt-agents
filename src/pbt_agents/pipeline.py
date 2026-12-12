"""File plumbing for the end-to-end `pbt-repair` skill (`.claude/skills/pbt-repair/SKILL.md`): the repair loop.

A run lives in a work directory, split into chunks of tasks so that a crash or a bad task costs one
chunk and finished chunks are never redone. Each chunk runs the repair loop on its own:

    RUN/plan.json
    RUN/chunk-00/
      mutants.jsonl, tasks.json            prepare
      witnesses.json                       witnesses workflow (saved with `result`); never changed afterwards
      current/programs.jsonl               the programs under test now: the mutants, replaced by adopted repairs
      current/tests.json                   witnesses.json with the adopted property / property-set repairs
      verdict_log.json                     every verdict settled so far (pbt_agents.verdict_log)
      labels.json                          human answers (kept across iterations: the witnesses never change)
      iter-00/ harness.jsonl votes.jsonl jobs.json state.json    test (and revote after labelling)
               repairs.json scored.jsonl                         repair workflow + `repair evaluate`
               adopted.json                                      adopt; closes the iteration
      iter-01/ ...

One iteration:  test -> [pending / label / revote] -> repair workflow on `ids` -> repair evaluate -> adopt
`test` runs the current properties on the current programs, votes on the failures, records the verdicts
in the log and writes repair jobs that carry the log. `adopt` makes every repair that passed its own
checks (including the log; never the held-out canonical) current. The loop stops when no property fails
on any program (pass), when failures remain but nothing can be repaired (stuck), or at the budget.

    uv run python -m pbt_agents.pipeline prepare RUN [--ids ID... | --ids-file F | --tasks T... | --sample N] [--chunk-size 20]
    uv run python -m pbt_agents.pipeline status  RUN
    uv run python -m pbt_agents.pipeline result  WORKFLOW_OUTPUT_FILE --out FILE   # save a workflow's return value
    uv run python -m pbt_agents.pipeline test    CHUNK_DIR [--tau 0.5] [--examples 200] [--max-iters 3]
    uv run python -m pbt_agents.pipeline pending CHUNK_DIR                          # inputs a human must decide
    uv run python -m pbt_agents.pipeline label   CHUNK_DIR --item N --choice K|reject  # answer one of them
    uv run python -m pbt_agents.pipeline revote  CHUNK_DIR [--tau 0.5]              # redo vote + log + jobs after labelling
    uv run python -m pbt_agents.pipeline ids     CHUNK_DIR|JOBS.json                # args for the repair workflow
    uv run python -m pbt_agents.pipeline adopt   CHUNK_DIR                          # make passing repairs current
    uv run python -m pbt_agents.pipeline report  RUN                                # summary over all chunks
    uv run python -m pbt_agents.pipeline stats   RUN [--json F]                     # rates with confidence intervals
    uv run python -m pbt_agents.pipeline cost    RUN [--sessions DIR ...]           # write chunk-NN/cost.json from the workflow runs
"""
from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path

from pbt_agents import private

WITNESS_BATCH, WITNESS_AGENTS_PER_BATCH = 5, 8   # witnesses.js defaults: 3 implementers + 3 property sets + 1 properties + 1 cross-check
MAX_ITERS = 3


def _jsonl(path) -> list[dict]:
    return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]


def _write_jsonl(path, rows) -> None:
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows))


def _json(path, default=None):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else default


def _write(path, obj) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, indent=1))


def _chunks(run: Path) -> list[Path]:
    return sorted(p for p in run.glob("chunk-*") if p.is_dir())


def _run_chunks(run: Path) -> list[Path]:
    """The chunks of an existing run; exits with the runs that do exist if `run` is not one."""
    chunks = _chunks(run)
    if not chunks:
        runs = sorted(p.name for p in run.parent.glob("*") if p.is_dir() and (p / "plan.json").exists())
        sys.exit(f"{run} is not a run directory ({'does not exist' if not run.exists() else 'no chunks'}). "
                 f"Runs in {run.parent}/: {', '.join(runs) or 'none'}")
    return chunks


def _run_source(run: Path) -> str:
    """The bug source a run was prepared from (runs made before sources existed hold humanevalplus mutants)."""
    run = Path(run)
    plan = _json(run / "plan.json") or _json(run.parent / "plan.json")   # a chunk dir has the plan one level up
    return plan.get("source", private.DEFAULT_SOURCE) if isinstance(plan, dict) else private.DEFAULT_SOURCE


def _iters(d: Path) -> list[Path]:
    return sorted(p for p in d.glob("iter-*") if p.is_dir())


def _latest(d: Path) -> Path:
    its = _iters(d)
    if not its:
        sys.exit(f"{d} has no iterations yet: run `test` first")
    return its[-1]


# --------------------------------------------------------------------------- prepare

def prepare(a) -> None:
    path = a.mutants or private.public_path(a.source)
    rows = _jsonl(path)
    if rows and private.source_of_rows(rows) != a.source:
        sys.exit(f"{path} holds {private.source_of_rows(rows)} rows, not {a.source}: pass the matching --source")
    if rows and "canonical_solution" in rows[0]:
        sys.exit(f"{path} still holds canonical solutions: run `uv run python -m pbt_agents.private split --source {a.source}` first")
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
        if old.get("source", private.DEFAULT_SOURCE) != a.source and not a.force:
            sys.exit(f"{run} holds a {old.get('source', private.DEFAULT_SOURCE)} run; a {a.source} run needs its own work directory "
                     f"(e.g. {private.SOURCES[a.source]['runs']}/NAME)")
        if old.get("mutant_ids") == chosen and old.get("chunk_size") == a.chunk_size:
            print(f"{run} already holds exactly this selection: nothing changed, resume with `status`")
            return
        if not a.force:
            sys.exit(f"{run} already holds a different run ({len(old.get('mutant_ids', []))} mutants). Use another work directory, "
                     f"or pass --force to delete its chunks and start over.")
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
    (run / "plan.json").write_text(json.dumps({"source": a.source, "mutant_ids": chosen, "chunk_size": a.chunk_size, "chunks": plan}, indent=1))
    n_t, n_m = len(tids), len(sel)
    wit = sum(-(-c["tasks"] // WITNESS_BATCH) * WITNESS_AGENTS_PER_BATCH for c in plan)
    print(f"source: {a.source}")
    print(f"{n_m} mutants over {n_t} tasks -> {len(plan)} chunks of up to {a.chunk_size} tasks in {run}/")
    for c in plan:
        print(f"  {c['chunk']}: {c['tasks']} tasks, {c['mutants']} mutants")
    print(f"agents (upper bound): witnesses workflow {wit}; repair workflow per loop iteration at most {n_m} program agents "
          f"plus one per wrong property / property set (usually few); iterations up to the budget (default {MAX_ITERS})")


# --------------------------------------------------------------------------- workflow results / job ids

def result(a) -> None:
    d = json.loads(Path(a.file).read_text())
    if "result" not in d or d["result"] is None:
        sys.exit(f"{a.file} has no result (logs: {d.get('logs')})")
    _write(a.out, d["result"])
    print(f"saved {len(d['result'])} results -> {a.out}")


def ids(a) -> None:
    p = Path(a.target)
    path = (_latest(p) / "jobs.json") if p.is_dir() else p
    j = json.loads(path.read_text())
    print(json.dumps({"jobsPath": str(path), "ids": [x["id"] for x in j["jobs"]],
                      "propertyIds": [x["id"] for x in j.get("property_jobs", [])],
                      "generatorIds": [x["id"] for x in j.get("generator_jobs", [])]}))


# --------------------------------------------------------------------------- one iteration: test, vote, log, jobs

def _current(d: Path) -> tuple[list[dict], list[dict]]:
    """-> (tests, programs) under test now; created from witnesses.json and mutants.jsonl on first use."""
    cur = d / "current"
    if not (cur / "tests.json").exists():
        if not (d / "witnesses.json").exists():
            sys.exit(f"{d}/witnesses.json not found: run the witnesses workflow and `result` first")
        cur.mkdir(exist_ok=True)
        shutil.copy(d / "witnesses.json", cur / "tests.json")
        _write_jsonl(cur / "programs.jsonl", _jsonl(d / "mutants.jsonl"))
    return json.loads((cur / "tests.json").read_text()), _jsonl(cur / "programs.jsonl")


def _vote_log_jobs(d: Path, it: Path, tests: list[dict], programs: list[dict], rows: list[dict], tau: float) -> None:
    from pbt_agents import repair as R
    from pbt_agents import verdict_log as VL
    from pbt_agents import vote as V
    n = int(it.name.split("-")[1])
    labels = _json(d / "labels.json", {})
    failed = [r for r in rows if r["status"] == "failed"]
    recs = V.vote(tests, rows, programs, tau, labels, interactive=False) if failed else []
    _write_jsonl(it / "votes.jsonl", recs)
    log = VL.load(d / "verdict_log.json")
    added = VL.record(log, n, recs, programs)
    VL.save(d / "verdict_log.json", log)
    jobs = R.make_jobs(tests, recs, programs, log)
    _write(it / "jobs.json", jobs)
    if recs:
        print(f"\nvoting on failing inputs (tau={tau})\n{V.summarize(recs)}")
    print(f"verdict log: +{sum(added.values())} this iteration ({', '.join(f'{k}={v}' for k, v in sorted(added.items())) or 'none'}); "
          f"total {VL.summary(log)}")
    n_jobs = len(jobs["jobs"]) + len(jobs["property_jobs"]) + len(jobs["generator_jobs"])
    pend = [r for r in recs if r.get("decision") == "pending"]
    mut_fail = sorted({r["candidate"] for r in failed if r["kind"] == "mutant"})
    canon_fail = [r for r in failed if r["kind"] == "canonical"]
    if not mut_fail:
        state = "pass"
    elif pend:
        state = "ask"
    elif n_jobs:
        state = "repair"
    else:
        state = "stuck"
    _write(it / "state.json", {"state": state, "failing_programs": mut_fail, "canonical_failures": len(canon_fail),
                               "pending": len(pend), "jobs": {"programs": len(jobs["jobs"]), "properties": len(jobs["property_jobs"]),
                                                              "property_sets": len(jobs["generator_jobs"])}})
    what = {"pass": "no property fails on any program: the loop is done",
            "ask": f"{len(pend)} input(s) need a human answer (pending / label / revote), then repair",
            "repair": f"repair {len(jobs['jobs'])} program(s), {len(jobs['property_jobs'])} propert(y/ies), "
                      f"{len(jobs['generator_jobs'])} property set(s) (ids -> repair workflow -> repair evaluate -> adopt)",
            "stuck": f"{len(mut_fail)} program(s) still fail but nothing can be repaired (unresolved, probe_error or dismissed runs only)"}[state]
    print(f"\nLOOP {it.name}: {state}: {what}" + (f"; note: {len(canon_fail)} canonical failure(s), see harness summary" if canon_fail else ""))


def test(a) -> None:
    from pbt_agents import harness as H
    from pbt_agents.sandbox.runner import SandboxUnavailable
    d = Path(a.chunk)
    tests, programs = _current(d)
    its = _iters(d)
    if its and not (its[-1] / "adopted.json").exists():
        it = its[-1]                                   # re-test an iteration that has not repaired anything yet
        if (it / "repairs.json").exists():
            sys.exit(f"{it.name} already has repairs: run `adopt` to close it (or delete {it}/repairs.json to redo the test)")
        if (_json(it / "state.json") or {}).get("state") in ("pass", "stuck"):
            print(f"LOOP {it.name}: already {_json(it / 'state.json')['state']}; nothing to do")
            return
    else:
        if len(its) >= a.max_iters:
            print(f"LOOP: budget reached ({len(its)} iterations, --max-iters {a.max_iters}); stopping")
            return
        it = d / f"iter-{len(its):02d}"
        it.mkdir()
    try:
        rows = H.run(tests, programs, a.examples, a.timeout)
        _write_jsonl(it / "harness.jsonl", rows)
        print(f"== {d.name}/{it.name}\n" + H.summarize(rows))
        _vote_log_jobs(d, it, tests, programs, rows, a.tau)
    except SandboxUnavailable as e:
        sys.exit(f"sandbox unavailable: {e}")


def revote(a) -> None:
    d = Path(a.chunk)
    it = _latest(d)
    if (it / "adopted.json").exists():
        sys.exit(f"{it.name} is closed (repairs adopted): run `test` for the next iteration")
    tests, programs = _current(d)
    _vote_log_jobs(d, it, tests, programs, _jsonl(it / "harness.jsonl"), a.tau)


# --------------------------------------------------------------------------- human answers

def pending_items(d: Path) -> list[dict]:
    it = _latest(d)
    mut = {m["task_id"]: m["prompt"] for m in _jsonl(d / "mutants.jsonl")}
    recs = [r for r in _jsonl(it / "votes.jsonl") if r.get("type", "call") == "call" and r["decision"] == "pending"]
    out = []
    for r in sorted(recs, key=lambda r: (r["task_id"], r["input_repr"])):
        sets = r.get("set_votes") or {}
        out.append({"item": len(out), "task_id": r["task_id"], "prompt": mut.get(r["task_id"], ""), "input": r["input_repr"],
                    "options": [{"choice": i, "output": k, "witnesses": v, "property_sets": sets.get(k, [])}
                                for i, (k, v) in enumerate(r["witness_outputs"].items())],
                    "margin": r.get("margin"), "program_outputs": {c: v["output"] for c, v in r.get("verdicts", {}).items()}})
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
    labels = _json(lp, {})
    if a.choice == "reject":
        labels[V._key(it["task_id"], it["input"])] = {"reject": True}
    else:
        opt = next((o for o in it["options"] if str(o["choice"]) == a.choice), None)
        if opt is None:
            sys.exit(f"choice must be one of {[o['choice'] for o in it['options']]} or 'reject'")
        labels[V._key(it["task_id"], it["input"])] = {"y_star": opt["output"]}
    lp.write_text(json.dumps(labels, indent=1))
    print(f"saved answer for {it['task_id']} {it['input'][:80]}")


# --------------------------------------------------------------------------- adopt repairs

def adopt(a) -> None:
    """Make every repair that passed its own checks (confirmed cases, regressions and the verdict log; never the
    held-out canonical) current, and close the iteration."""
    d = Path(a.chunk)
    it = _latest(d)
    if (it / "adopted.json").exists():
        sys.exit(f"{it.name} already adopted its repairs: run `test` for the next iteration")
    sc = it / "scored.jsonl"
    if not sc.exists():
        sys.exit(f"{sc} not found: run the repair workflow and `repair evaluate ... --out {sc}` first")
    jobs = json.loads((it / "jobs.json").read_text())
    pj = {j["id"]: j for j in jobs.get("property_jobs", [])}
    gj = {j["id"]: j for j in jobs.get("generator_jobs", [])}
    tests, programs = _current(d)
    tm, pm = {t["id"]: t for t in tests}, {p["id"]: p for p in programs}
    n = int(it.name.split("-")[1])
    done = {"programs": [], "properties": [], "property_sets": [], "not_adopted": []}
    for r in _jsonl(sc):
        if not r.get("checks_pass"):
            why = (f"breaks {r['log_violations']} settled verdict(s)" if r.get("log_violations")
                   else "does not pass its confirmed checks")
            done["not_adopted"].append({"id": r["id"], "target": r.get("target"), "why": why})
            continue
        if r.get("target") == "program" and r["id"] in pm:
            pm[r["id"]]["code"] = r["code"]
            pm[r["id"]].setdefault("repaired_in", []).append(n)
            done["programs"].append(r["id"])
        elif r["id"] in pj:
            for p in tm[r["task_id"]]["properties"]:
                if p["name"] == pj[r["id"]]["property"]:
                    p["code"] = r["code"]
            done["properties"].append(r["id"])
        elif r["id"] in gj:
            for ps in tm[r["task_id"]]["propertySets"]:
                if ps["name"] == gj[r["id"]]["propset"]:
                    ps["precondition"] = ps["generator"] = r["code"]
            done["property_sets"].append(r["id"])
    _write(d / "current" / "tests.json", tests)
    _write_jsonl(d / "current" / "programs.jsonl", programs)
    _write(it / "adopted.json", done)
    n_ad = len(done["programs"]) + len(done["properties"]) + len(done["property_sets"])
    print(f"{it.name}: adopted {len(done['programs'])} program(s), {len(done['properties'])} propert(y/ies), "
          f"{len(done['property_sets'])} property set(s)")
    for x in done["not_adopted"]:
        print(f"  not adopted: {x['id']} ({x['why']})")
    print("LOOP: " + ("next: `test` (the repairs may expose new failures, which are judged the same way)" if n_ad
                      else "stuck: no repair passed its checks, so another iteration would test the same artifacts"))


# --------------------------------------------------------------------------- status / report

def _is_one_pass(d: Path) -> bool:
    """A chunk from the previous one-pass version: its results sit in the chunk directory, not in iter-*/."""
    return not _iters(d) and (d / "harness.jsonl").exists()


def _chunk_state(d: Path) -> str:
    if not (d / "witnesses.json").exists():
        return "next: witnesses workflow"
    its = _iters(d)
    if _is_one_pass(d):
        return "one-pass layout (no repair loop)"
    if not its:
        return "next: test (iteration 0)"
    it = its[-1]
    st = (_json(it / "state.json") or {}).get("state")
    if (it / "adopted.json").exists():
        ad = _json(it / "adopted.json")
        if not (ad["programs"] or ad["properties"] or ad["property_sets"]):
            return f"done: stuck after {it.name} (no repair adopted)"
        return f"next: test (iteration {len(its)})"
    if st in ("pass", "stuck"):
        return f"done: {st} at {it.name}"
    if st == "ask":
        return f"{it.name}: answer pending inputs (pending / label / revote)"
    if not (it / "repairs.json").exists():
        return f"{it.name}: next: repair workflow (ids)"
    if not (it / "scored.jsonl").exists():
        return f"{it.name}: next: repair evaluate"
    return f"{it.name}: next: adopt"


def status(a) -> None:
    for d in _run_chunks(Path(a.run)):
        print(f"{d.name}: {len(_iters(d))} iteration(s); {_chunk_state(d)}")


def _report_one_pass(d: Path, mutants: list[dict], tot) -> None:
    """Report a chunk of the previous version: one harness pass, one round of repairs, nothing re-tested."""
    harness_rows = _jsonl(d / "harness.jsonl")
    votes = _jsonl(d / "votes.jsonl") if (d / "votes.jsonl").exists() else []
    scored = {r["id"]: r for r in (_jsonl(d / "scored.jsonl") if (d / "scored.jsonl").exists() else [])}
    tests = _jsonl(d / "scored.tests.jsonl") if (d / "scored.tests.jsonl").exists() else []
    runs, verdicts_any = defaultdict(int), defaultdict(set)
    for r in votes:
        if r.get("type") == "row":
            runs[r["verdict"]] += 1
            verdicts_any[r["candidate"]].add(r["verdict"])
    failed = {r["candidate"] for r in harness_rows if r["kind"] == "mutant" and r["status"] == "failed"}
    canon = [r for r in harness_rows if r["kind"] == "canonical"]
    print("one-pass layout: harness, vote, one round of repairs (no re-test, no verdict log)")
    print(f"- runs: " + (", ".join(f"{k}={v}" for k, v in sorted(runs.items())) or "none")
          + f"; canonical runs failing a property: {sum(r['status'] == 'failed' for r in canon)} of {len(canon)}")
    print("programs:")
    for m in mutants:
        s = scored.get(m["id"])
        print(f"  {m['id']}: {'confirmed buggy' if 'bug' in verdicts_any[m['id']] else 'never confirmed buggy'}; "
              f"{'fails a property' if m['id'] in failed else 'passes every property'}"
              + (f"; program repair vs held-out canonical: {s['verdict']}" if s else "; no program repair"))
        tot["confirmed"] += "bug" in verdicts_any[m["id"]]
        tot["failing_before"] += m["id"] in failed
        if s:
            tot["repair_scored"] += 1
            tot[f"canonical_{s['verdict']}"] += 1
    for s in tests:
        print(f"  test repair {s['id']}: {s.get('verdict')}"
              f"{'; log violations ' + str(s['log_violations']) if s.get('log_violations') else ''}")


def report(a) -> None:
    from pbt_agents import verdict_log as VL
    run = Path(a.run)
    chunks = _run_chunks(run)
    print(f"# pbt-repair report for {run}\nsource: {_run_source(run)}")
    tot = defaultdict(int)
    for d in chunks:
        its = _iters(d)
        mutants = _jsonl(d / "mutants.jsonl")
        tot["mutants"] += len(mutants)
        print(f"\n## {d.name}: {len(mutants)} mutants, {len(its)} iteration(s); {_chunk_state(d)}")
        if _is_one_pass(d):
            tot["one_pass"] += 1
            _report_one_pass(d, mutants, tot)
            continue
        if not its:
            print("no results yet")
            continue
        verdicts_any, scored = defaultdict(set), {}
        for it in its:
            st = _json(it / "state.json") or {}
            runs = defaultdict(int)
            for r in _jsonl(it / "votes.jsonl") if (it / "votes.jsonl").exists() else []:
                if r.get("type") == "row":
                    runs[r["verdict"]] += 1
                    verdicts_any[r["candidate"]].add(r["verdict"])
            ad = _json(it / "adopted.json") or {}
            for r in _jsonl(it / "scored.jsonl") if (it / "scored.jsonl").exists() else []:
                scored[r["id"]] = {**r, "iter": it.name, "adopted": r["id"] in sum((ad.get(k, []) for k in
                                                                                    ("programs", "properties", "property_sets")), [])}
            print(f"- {it.name}: {st.get('state', '?')}; {len(st.get('failing_programs', []))} program(s) failing; runs: "
                  + (", ".join(f"{k}={v}" for k, v in sorted(runs.items())) or "none")
                  + (f"; adopted {len(ad.get('programs', []))} program / {len(ad.get('properties', []))} property / "
                     f"{len(ad.get('property_sets', []))} property-set repair(s)" if ad else "")
                  + (f"; not adopted: {', '.join(x['id'] for x in ad.get('not_adopted', []))}" if ad.get("not_adopted") else ""))
        last = _jsonl(its[-1] / "harness.jsonl") if its and (its[-1] / "harness.jsonl").exists() else []
        still = {r["candidate"] for r in last if r["kind"] == "mutant" and r["status"] == "failed"}
        cur = {p["id"]: p for p in _jsonl(d / "current" / "programs.jsonl")} if (d / "current" / "programs.jsonl").exists() else {}
        print("programs (final):")
        for m in mutants:
            p = cur.get(m["id"], m)
            s = scored.get(m["id"])
            canon = f"; held-out canonical check of the adopted repair: {s['verdict']}" if s and s["adopted"] else ""
            fate = ("repaired in " + ", ".join(f"iter-{i:02d}" for i in p.get("repaired_in", [])) if p.get("repaired_in")
                    else "not repaired")
            caught = "confirmed buggy" if "bug" in verdicts_any[m["id"]] else "never confirmed buggy"
            print(f"  {m['id']}: {caught}; {fate}; {'still fails a property' if m['id'] in still else 'passes every property'}{canon}")
            tot["confirmed"] += "bug" in verdicts_any[m["id"]]
            tot["repaired"] += bool(p.get("repaired_in"))
            tot["passing"] += m["id"] not in still and bool(last)
            if s and s["adopted"] and s["target"] == "program":
                tot[f"canonical_{s['verdict']}"] += 1
        tests = [s for s in scored.values() if s.get("target") in ("property", "generator")]
        for s in tests:
            print(f"  test repair {s['id']} ({s['iter']}): {s['verdict']}{'; adopted' if s['adopted'] else '; not adopted'}"
                  f"{'; log violations ' + str(s['log_violations']) if s.get('log_violations') else ''}")
        if (d / "verdict_log.json").exists():
            print(f"verdict log: {VL.summary(VL.load(d / 'verdict_log.json'))}")
    if tot["one_pass"]:
        print(f"\n## total (one-pass layout): {tot['mutants']} mutants; {tot['confirmed']} confirmed buggy; "
              f"{tot['failing_before']} fail a property; {tot['repair_scored']} program repairs scored vs the held-out canonical: "
              f"repaired={tot['canonical_repaired']}, plausible_only={tot['canonical_plausible_only']}, failed={tot['canonical_failed']}")
        print(f"files: {run}/chunk-*/")
        return
    print(f"\n## total: {tot['mutants']} mutants; {tot['confirmed']} confirmed buggy; {tot['repaired']} repaired; "
          f"{tot['passing']} pass every property at the end; adopted program repairs vs the held-out canonical: "
          f"repaired={tot['canonical_repaired']}, plausible_only={tot['canonical_plausible_only']}, failed={tot['canonical_failed']}")
    print(f"files: {run}/chunk-*/ (current/, verdict_log.json, iter-*/)")


# --------------------------------------------------------------------------- stats

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for k successes out of n."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / den
    return (max(0.0, mid - half), min(1.0, mid + half))


def _rate(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": (k / n if n else None), "ci95": [round(lo, 4), round(hi, 4)]}


def _fmt(r: dict) -> str:
    if not r["n"]:
        return f"{r['k']}/{r['n']} (n/a)"
    return f"{r['k']}/{r['n']} ({100 * r['rate']:.1f}%, 95% CI {100 * r['ci95'][0]:.1f}-{100 * r['ci95'][1]:.1f}%)"


def _chunk_files(d: Path) -> dict:
    """The results of one chunk, whichever layout it is in: first-pass harness, votes, scored repairs, state per iteration."""
    its = _iters(d)
    exists = lambda p: _jsonl(p) if p.exists() else []
    if _is_one_pass(d):
        return {"layout": "one-pass", "first": exists(d / "harness.jsonl"), "votes": exists(d / "votes.jsonl"),
                "scored": exists(d / "scored.jsonl") + exists(d / "scored.tests.jsonl"), "states": [], "adopted": []}
    return {"layout": "loop", "first": exists(its[0] / "harness.jsonl") if its else [],
            "votes": sum((exists(i / "votes.jsonl") for i in its), []),
            "scored": sum((exists(i / "scored.jsonl") for i in its), []),
            "states": [(i.name, (_json(i / "state.json") or {})) for i in its],
            "adopted": [(_json(i / "adopted.json") or {}) for i in its]}


def compute_stats(run: Path) -> dict:
    chunks = _run_chunks(run)
    S = {"chunks": len(chunks), "layouts": defaultdict(int), "mutants": 0, "first_failed": 0, "confirmed": 0,
         "sole_catcher": 0, "canon_runs": 0, "canon_failed": 0, "canon_tasks_failing": set(),
         "decisions": defaultdict(int), "margin": defaultdict(lambda: [0, 0]), "verdicts": defaultdict(int), "probe_errors": [],
         "repair": defaultdict(lambda: defaultdict(int)), "caught_before": 0, "caught_after": 0, "caught_total": 0,
         "log_violations": 0, "not_adopted": 0, "adopted": 0, "convergence": defaultdict(lambda: [0, 0]),
         "end_states": defaultdict(int), "program_repaired_of_confirmed": 0, "cost": defaultdict(float), "cost_chunks": 0, "dataset_tests": [0, 0]}
    for d in chunks:
        f = _chunk_files(d)
        S["layouts"][f["layout"]] += 1
        mutants = [m["id"] for m in _jsonl(d / "mutants.jsonl")]
        S["mutants"] += len(mutants)
        catchers = defaultdict(set)
        for r in f["first"]:
            if r["kind"] == "canonical":
                S["canon_runs"] += 1
                if r["status"] == "failed":
                    S["canon_failed"] += 1
                    S["canon_tasks_failing"].add(r["task_id"])
            elif r["status"] == "failed":
                catchers[r["candidate"]].add((r["propset"], r["property"]))
        S["first_failed"] += sum(m in catchers for m in mutants)
        S["sole_catcher"] += sum(len(catchers[m]) == 1 for m in mutants)
        confirmed = set()
        for r in f["votes"]:
            if r.get("type") == "row":
                S["verdicts"][r["verdict"]] += 1
                if r["verdict"] == "bug":
                    confirmed.add(r["candidate"])
            elif r.get("type") == "call":
                S["decisions"][r.get("decision")] += 1
                if r.get("decision") not in ("rejected", "error"):   # an output vote took place
                    m = S["margin"][r.get("decision")]
                    m[1] += 1
                    m[0] += r.get("margin") is None or r["margin"] < 1 - 1e-9
                if r.get("decision") == "error":
                    e = r.get("error") or {}
                    S["probe_errors"].append(f"{r['task_id']} {r['input_repr'][:60]}: {e.get('cause', 'cause not recorded')}")
        S["confirmed"] += len(confirmed & set(mutants))
        prog = {}
        for r in f["scored"]:
            S["repair"][r.get("target", "?")][r["verdict"]] += 1
            S["log_violations"] += r.get("log_violations") or 0
            if r.get("target") in ("property", "generator"):
                S["caught_before"] += r.get("mutants_caught_before", 0)
                S["caught_after"] += r.get("mutants_caught_after", 0)
                S["caught_total"] += r.get("mutants_total", 0)
            if r.get("target") == "program" and "dataset_tests_pass" in r:   # sources that carry the benchmark's own tests
                S["dataset_tests"][0] += bool(r["dataset_tests_pass"])
                S["dataset_tests"][1] += 1
            if r.get("target") == "program" and r["verdict"] == "repaired":
                prog[r["id"]] = r
        S["program_repaired_of_confirmed"] += len(set(prog) & confirmed)
        for i, (name, st) in enumerate(f["states"]):
            S["convergence"][i][0] += len(st.get("failing_programs", []))
            S["convergence"][i][1] += 1
        for ad in f["adopted"]:
            S["adopted"] += len(ad.get("programs", [])) + len(ad.get("properties", [])) + len(ad.get("property_sets", []))
            S["not_adopted"] += len(ad.get("not_adopted", []))
        if f["states"]:
            S["end_states"][f["states"][-1][1].get("state", "?")] += 1
        cost = _json(d / "cost.json")
        if cost:
            S["cost_chunks"] += 1
            for k, v in cost.items():
                S["cost"][k] += v
    return S


def stats(a) -> None:
    run = Path(a.run)
    S = compute_stats(run)
    n = S["mutants"]
    out = {"run": str(run), "source": _run_source(run), "chunks": S["chunks"], "layouts": dict(S["layouts"]), "mutants": n,
           "detection": {"failed_a_property_first_pass": _rate(S["first_failed"], n),
                         "confirmed_buggy_by_vote": _rate(S["confirmed"], n),
                         "caught_by_exactly_one_property": _rate(S["sole_catcher"], n),
                         "canonical_runs_failing_a_property": _rate(S["canon_failed"], S["canon_runs"]),
                         "canonical_tasks_failing_a_property": sorted(S["canon_tasks_failing"])},
           "vote": {"run_verdicts": dict(S["verdicts"]), "input_decisions": dict(S["decisions"]),
                    "margin_below_1": {"overall": _rate(sum(v[0] for v in S["margin"].values()), sum(v[1] for v in S["margin"].values())),
                                       "by_decision": {k: _rate(*v) for k, v in S["margin"].items()}},
                    "probe_errors": S["probe_errors"]},
           "repair": {t: dict(v) for t, v in S["repair"].items()},
           "program_repaired_of_confirmed_buggy": _rate(S["program_repaired_of_confirmed"], S["confirmed"]),
           "program_repairs_passing_dataset_tests": _rate(*S["dataset_tests"]) if S["dataset_tests"][1] else "not available for this source",
           "test_repairs": {"mutants_caught_before": S["caught_before"], "mutants_caught_after": S["caught_after"],
                            "of": S["caught_total"], "log_violations": S["log_violations"]},
           "loop": {"failing_programs_at_each_iteration": {f"iter-{i:02d}": v[0] for i, v in sorted(S["convergence"].items())},
                    "chunk_end_states": dict(S["end_states"]), "adopted": S["adopted"], "not_adopted": S["not_adopted"]},
           "cost": ({k: v for k, v in S["cost"].items()} | {"chunks_with_cost": S["cost_chunks"]}) if S["cost_chunks"] else "not recorded"}
    print(f"# pbt-repair stats for {run}\nsource: {out['source']}\n{n} mutants in {S['chunks']} chunk(s) ({dict(S['layouts'])})")
    print("\n## detection")
    for k in ("failed_a_property_first_pass", "confirmed_buggy_by_vote", "caught_by_exactly_one_property",
              "canonical_runs_failing_a_property"):
        print(f"  {k.replace('_', ' ')}: {_fmt(out['detection'][k])}")
    if S["canon_tasks_failing"]:
        print(f"  tasks with a canonical failure: {', '.join(sorted(S['canon_tasks_failing']))}")
    print("\n## vote")
    print(f"  run verdicts: {dict(S['verdicts'])}\n  input decisions: {dict(S['decisions'])}")
    mg = out["vote"]["margin_below_1"]
    print(f"  inputs with margin < 1 (of those with an output vote): {_fmt(mg['overall'])}")
    for k, r in sorted(mg["by_decision"].items(), key=lambda kv: str(kv[0])):
        print(f"    {k}: {_fmt(r)}")
    for e in S["probe_errors"]:
        print(f"  probe error: {e}")
    print("\n## repair")
    for t, v in S["repair"].items():
        tot = sum(v.values())
        print(f"  {t}: {tot} scored; " + "; ".join(f"{k} {_fmt(_rate(c, tot))}" for k, c in sorted(v.items())))
    print(f"  confirmed-buggy mutants with a program repair that agrees with the canonical solution: "
          f"{_fmt(out['program_repaired_of_confirmed_buggy'])}")
    if S["dataset_tests"][1]:
        print(f"  program repairs that pass the benchmark's own tests: {_fmt(out['program_repairs_passing_dataset_tests'])}")
    tr = out["test_repairs"]
    if tr["of"]:
        print(f"  test repairs: mutants caught {tr['mutants_caught_before']} -> {tr['mutants_caught_after']} of {tr['of']}; "
              f"log violations {tr['log_violations']}")
    if S["layouts"].get("loop"):
        print("\n## loop")
        print("  programs failing a property at the start of each iteration: "
              + (", ".join(f"{k}={v}" for k, v in out["loop"]["failing_programs_at_each_iteration"].items()) or "none"))
        print(f"  chunk end states: {dict(S['end_states'])}; repairs adopted {S['adopted']}, not adopted {S['not_adopted']}")
    print("\n## cost")
    print("  " + ("not recorded (run `pipeline cost RUN` to write chunk-NN/cost.json)"
                  if out["cost"] == "not recorded" else json.dumps(out["cost"])))
    c = out["cost"]
    if c != "not recorded" and c.get("tokens"):
        rates = [("mutant", n), ("confirmed-buggy mutant", S["confirmed"]),
                 ("program repair that agrees with the canonical solution", S["program_repaired_of_confirmed"])]
        print("  tokens per " + "; per ".join(f"{k}: {c['tokens'] / m:,.0f}" for k, m in rates if m))
    print("\nnot computed: baselines, model/effort ablations, per-mutation-type breakdown, variance across seeds")
    if a.json:
        _write(a.json, out)
        print(f"-> {a.json}")


# --------------------------------------------------------------------------- cost

def _workflow_files(dirs: list[Path]) -> list[Path]:
    """Claude Code saves every workflow run as <session>/workflows/wf_*.json under ~/.claude/projects/<project>/."""
    out = []
    for d in dirs:
        out += sorted(d.glob("*/workflows/wf_*.json")) + sorted(d.glob("workflows/wf_*.json"))
    return out


def _workflow_chunk(w: dict, chunks: dict[str, tuple[Path, set[str]]], run: Path) -> Path | None:
    """The chunk a workflow run belongs to: repairs name their jobs file; witnesses get exactly the chunk's tasks."""
    args = w.get("args") or {}
    jobs = args.get("jobsPath")
    if jobs:
        for parent in Path(jobs).resolve().parents:
            if parent.parent == run.resolve() and parent.name in chunks:
                return chunks[parent.name][0]
        return None
    tasks = args.get("tasks")
    if isinstance(tasks, str):
        tasks = _json(Path(tasks), [])
    ids = {t.get("id") for t in tasks or [] if isinstance(t, dict)}
    return next((d for d, tids in chunks.values() if ids and ids == tids), None)


def cost(a) -> None:
    """Write RUN/chunk-NN/cost.json (flat numbers, summed by `stats`) from the workflow runs Claude Code saved."""
    run = Path(a.run)
    chunks = {d.name: (d, {t["id"] for t in _json(d / "tasks.json", [])}) for d in _run_chunks(run)}
    dirs = [Path(x).expanduser() for x in a.sessions] or \
        [Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(Path.cwd()))]
    files = _workflow_files(dirs)
    if not files:
        sys.exit(f"no workflow runs found under {', '.join(map(str, dirs))} (use --sessions DIR)")
    per: dict[Path, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    seen = 0
    for f in files:
        w = _json(f, {})
        d = _workflow_chunk(w, chunks, run)
        if d is None:
            continue
        seen += 1
        c, name = per[d], w.get("workflowName", "workflow")
        for key, v in (("tokens", w.get("totalTokens", 0)), ("agents", w.get("agentCount", 0)),
                       ("seconds", round(w.get("durationMs", 0) / 1000)), ("workflows", 1)):
            c[key] += v
            c[f"{name}_{key}"] += v
        if w.get("status") != "completed":
            c["workflows_not_completed"] += 1
    print(f"{seen} of {len(files)} workflow run(s) belong to {run}")
    for d in sorted(per):
        _write(d / "cost.json", dict(per[d]))
        c = per[d]
        print(f"  {d.name}: {c['tokens']:,.0f} tokens, {c['agents']:.0f} agents, {c['seconds']:.0f} s in {c['workflows']:.0f} workflow(s) -> {d / 'cost.json'}")
    for name in sorted(set(chunks) - {d.name for d in per}):
        print(f"  {name}: no workflow run found")


# --------------------------------------------------------------------------- CLI

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="select mutants and split them into chunks of tasks")
    p.add_argument("run", help=f"work directory; keep each source in its own, e.g. {private.SOURCES['humanevalpack']['runs']}/NAME")
    p.add_argument("--source", default=private.DEFAULT_SOURCE, choices=list(private.SOURCES), help="bug source (default humanevalplus)")
    p.add_argument("--mutants", help="public bugs file (default: the source's own)")
    p.add_argument("--ids", nargs="*"); p.add_argument("--ids-file"); p.add_argument("--tasks", nargs="*", help="all mutants of these task ids")
    p.add_argument("--sample", type=int, help="random sample of this many of the selected mutants"); p.add_argument("--seed", type=int, default=0)
    p.add_argument("--chunk-size", type=int, default=20, help="tasks per chunk")
    p.add_argument("--force", action="store_true", help="replace a different run already in this directory (deletes its chunks)")
    p = sub.add_parser("status"); p.add_argument("run")
    p = sub.add_parser("result", help="save the return value of a finished workflow (its task output file)")
    p.add_argument("file"); p.add_argument("--out", required=True)
    p = sub.add_parser("test", help="one loop iteration: run the current properties on the current programs, vote, log, jobs")
    p.add_argument("chunk"); p.add_argument("--tau", type=float, default=0.5); p.add_argument("--examples", type=int, default=200)
    p.add_argument("--timeout", type=float, default=120, help="sandbox timeout per program (seconds)")
    p.add_argument("--max-iters", type=int, default=MAX_ITERS, help="repair budget: iterations per chunk")
    p = sub.add_parser("ids", help="repair workflow args for the latest iteration"); p.add_argument("target", help="chunk dir or jobs file")
    p = sub.add_parser("pending"); p.add_argument("chunk")
    p = sub.add_parser("label"); p.add_argument("chunk"); p.add_argument("--item", type=int, required=True)
    p.add_argument("--choice", required=True, help="the option number, or 'reject' if the input is invalid")
    p = sub.add_parser("revote"); p.add_argument("chunk"); p.add_argument("--tau", type=float, default=0.5)
    p = sub.add_parser("adopt", help="make the repairs that passed their checks current; closes the iteration"); p.add_argument("chunk")
    p = sub.add_parser("report"); p.add_argument("run")
    p = sub.add_parser("cost", help="write chunk-NN/cost.json from the workflow runs Claude Code saved (tokens, agents, seconds)")
    p.add_argument("run"); p.add_argument("--sessions", nargs="*", default=[], help="directories holding session folders (default: this project's)")
    p = sub.add_parser("stats", help="rates with confidence intervals for a run (both layouts)")
    p.add_argument("run"); p.add_argument("--json", help="also write the numbers here")
    a = ap.parse_args()
    {"prepare": prepare, "status": status, "result": result, "test": test, "ids": ids, "pending": pending, "label": label,
     "revote": revote, "adopt": adopt, "report": report, "stats": stats, "cost": cost}[a.cmd](a)


if __name__ == "__main__":
    main()
