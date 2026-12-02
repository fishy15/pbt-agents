"""Vote on whether a failing input is legitimate and what the intended output y* is.

For every distinct failing input found by the harness (per task):

1. Precondition vote. Every property set's precondition is run on the input. If more than half of
   them reject it (False or raise), the input is rejected and the failure is dismissed.
2. Output vote. Otherwise every witness implementation and every program under test is run on the
   input; their outputs, grouped by equality (`eq`), are the candidate outputs. The programs under
   test do not vote. Each witness implementation votes for its own output (one that raises or times
   out abstains). Each witness property set whose precondition accepts the input votes for every
   candidate output on which all of its own properties hold, with the program replaced by a stub that
   returns that output at this input and the witness implementations' majority output at any other
   input a metamorphic property derives (a property that needs an output the witnesses do not agree on
   is left out; a set none of whose properties can decide abstains).
      votes(o) = implementation votes for o + property sets approving o
      margin   = (votes(top) - votes(runner-up)) / voters        (voters: implementations that
                 returned a value + property sets that took part; ties go to implementation votes)
   If margin >= tau, the top output is y*. With no property-set properties this is the plain
   implementation vote: the fraction for the largest group minus the fraction for the runner-up.
3. Otherwise the user is shown the task and the input and picks which output is right.
   Answers are saved in a labels file keyed by (task, input), so each question is asked once.
   Without a terminal the questions are printed and left "pending" (put answers in the labels file
   and rerun).

The inputs voted on are the *calls* the failing property run made to the program, not the property's
own arguments (a metamorphic property calls the program on inputs derived from them). Before that, the
input the generator produced for the property is checked with the precondition vote alone: if most
property sets reject it, the run is "generator_wrong" (the property set that generated it let an invalid
input through) and nothing else is judged. Otherwise every call of the failing run is judged and the run
gets one verdict: "bug" if some call returned something
other than y* (the program is wrong), "property_wrong" if every call was valid and returned y* yet the
property raised (the property is wrong), "dismissed" if a call was an invalid input (the property built
one), "unresolved" if some call has no y* (pending a human answer), "probe_error" if the sandbox
could not evaluate some call (timeout, crash, unparsable output; retried once, the cause is kept in
the call record's "error"). A probe_error is never put to the user.

    uv run python -m pbt_agents.vote WITNESSES.json HARNESS_ROWS.jsonl [--tau 0.5]
        [--source humanevalplus|humanevalpack] [--mutants FILE] [--labels data/labels.json] [--out votes.jsonl]

HARNESS_ROWS.jsonl is the harness `--out` file (it must contain `input_repr`).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pbt_agents import private
from pbt_agents.harness import source_of
from pbt_agents.sandbox.runner import MAX_CONCURRENT, SandboxUnavailable, run_code

# Runs inside the sandbox. __DATA__ is replaced by a Python string literal holding the job as JSON.
_SCRIPT = r'''
import copy, json, math, signal, sys

DATA = json.loads(__DATA__)
EP, T = DATA["entry_point"], DATA["call_timeout"]

class CallTimeout(Exception):
    pass

def _alarm(*_):
    raise CallTimeout("call exceeded %ss" % T)

signal.signal(signal.SIGALRM, _alarm)

def eq(a, b):
    if isinstance(a, float) or isinstance(b, float):
        try:
            return a == b or (math.isnan(a) and math.isnan(b)) or math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
        except TypeError:
            return False
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return type(a) is type(b) and len(a) == len(b) and all(eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(eq(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b

def short(x, n=300):
    s = x if isinstance(x, str) else repr(x)
    return s if len(s) <= n else s[:n] + "..."

def call(fn, args):
    signal.setitimer(signal.ITIMER_REAL, T)
    try:
        return "ok", fn(*copy.deepcopy(args))
    except CallTimeout as e:
        return "timeout", str(e)
    except Exception as e:
        return "raise", repr(e)[:200]
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)

def load(src):
    ns = {"__name__": "mod"}
    exec(src, ns)
    return ns

args = eval(DATA["args_repr"], {"nan": float("nan"), "inf": float("inf")})

pre = []
for ps in DATA["propsets"]:
    try:
        ns = {"__name__": "props"}
        exec(ps["precondition"], ns)
        try:
            exec(ps.get("generator") or "", ns)   # as in the harness: helpers the precondition uses may live here
        except BaseException:
            pass
        pre.append({"name": ps["name"], "accept": bool(ns["precondition"](*copy.deepcopy(args)))})
    except BaseException:
        pre.append({"name": ps["name"], "accept": False})

if DATA.get("pre_only"):
    print(json.dumps({"pre": pre})); sys.exit(0)

def full(v):
    r = repr(v)
    return r if len(r) <= 20000 else None

def place(v):
    """Index of the candidate output equal to v, adding a new candidate if there is none."""
    for i, g in enumerate(groups):
        if eq(g["value"], v):
            return i
    groups.append({"repr": short(v), "full": full(v), "value": v, "members": [], "sets": []})
    return len(groups) - 1

# Candidate outputs: every witness implementation's output and every program's output (programs do not vote).
groups, wits, wfns = [], [], []
for w in DATA["witnesses"]:
    try:
        fn = load(w["code"])[EP]
        k, v = call(fn, args)
        wfns.append(fn)
    except BaseException as e:
        k, v = "raise", "failed to load: %r" % (e,)
    row = {"name": w["name"], "kind": k, "repr": short(v), "group": None}
    if k == "ok":
        row["group"] = place(v)
        groups[row["group"]]["members"].append(w["name"])
    wits.append(row)

cands = []
for c in DATA["candidates"]:
    try:
        k, v = call(load(c["code"])[EP], args)
    except BaseException as e:
        k, v = "raise", "failed to load: %r" % (e,)
    cands.append({"id": c["id"], "kind": k, "repr": short(v), "group": place(v) if k == "ok" else None})

# Witness property sets vote too: a set whose precondition accepts the input approves every candidate output
# on which all of its properties hold. The program is replaced by a stub that returns the candidate at this
# input and, at any other input a metamorphic property derives, the output a strict majority of the witness
# implementations agree on (NoAnswer if they do not, and that property is then left out).
class NoAnswer(BaseException):
    pass

class PropTimeout(BaseException):
    pass

def _prof(*_):
    raise PropTimeout()

signal.signal(signal.SIGPROF, _prof)   # CPU-time limit per property run; ITIMER_REAL stays with call()
PT = DATA.get("prop_timeout", 5.0)
_maj = {}

def majority(a):
    key = repr(a)
    if key not in _maj:
        outs = [v for k, v in (call(fn, a) for fn in wfns) if k == "ok"]
        best = None
        for v in outs:
            if sum(eq(v, u) for u in outs) * 2 > len(outs):
                best = (v,); break
        _maj[key] = best
    return _maj[key]

def load_props(ps):
    """A property set is written as one module: its properties may share helpers defined next to the
    precondition, the generator or another property, so they are all loaded into one namespace."""
    ns = {"__name__": "witness_props"}
    for src in (ps.get("precondition") or "", ps.get("generator") or ""):
        try:
            exec(src, ns)
        except BaseException:
            pass
    for p in ps["properties"]:
        try:
            exec(p["code"], ns)
        except BaseException:
            pass
    fns = []
    for p in ps["properties"]:
        fn = ns.get("prop_" + p["name"])
        if callable(fn) and fn not in fns:
            fns.append(fn)
    return fns

def outcome_of(fn, value):
    """One property on one candidate output: "pass", "reject" (AssertionError), "error" (anything else), "skip"."""
    def stub(*a):
        if eq(tuple(a), tuple(args)):
            return copy.deepcopy(value)
        m = majority(a)
        if m is None:
            raise NoAnswer()
        return copy.deepcopy(m[0])
    signal.setitimer(signal.ITIMER_PROF, PT)
    try:
        fn(stub, *copy.deepcopy(args))
        return "pass"
    except (NoAnswer, PropTimeout):
        return "skip"
    except AssertionError:
        return "reject"
    except BaseException:
        return "error"
    finally:
        signal.setitimer(signal.ITIMER_PROF, 0)

def judge_all(fns, values):
    """-> per candidate: True (approves), False (rejects), None (cannot decide). A property that errors (or
    cannot decide) on every candidate is broken for this input and is left out; otherwise an error on one
    candidate counts as rejecting it (e.g. the output has the wrong type)."""
    table = [[outcome_of(fn, v) for v in values] for fn in fns]
    table = [row for row in table if any(o in ("pass", "reject") for o in row)]
    out = []
    for i in range(len(values)):
        col = [row[i] for row in table]
        if any(o in ("reject", "error") for o in col):
            out.append(False)
        elif any(o == "pass" for o in col):
            out.append(True)
        else:
            out.append(None)
    return out

set_voters = []
for ps, p in zip(DATA["propsets"], pre):
    if not p["accept"] or not ps.get("properties"):
        continue
    fns = load_props(ps)
    verdicts = judge_all(fns, [g["value"] for g in groups]) if fns and groups else []
    if any(v is not None for v in verdicts):
        set_voters.append(ps["name"])
        for g, v in zip(groups, verdicts):
            if v:
                g["sets"].append(ps["name"])

print(json.dumps({"pre": pre, "witnesses": wits, "cand": cands, "set_voters": set_voters,
                  "groups": [{"repr": g["repr"], "full": g["full"], "members": g["members"], "sets": g["sets"]} for g in groups]}))
'''


def decide(info: dict, tau: float) -> dict:
    """Apply the two votes to one sandbox report -> {"decision", "group", ...}. Pure, no I/O."""
    pre = info["pre"]
    accept = sum(p["accept"] for p in pre)
    base = {"pre_accept": accept, "pre_total": len(pre), "tau": tau}
    if len(pre) - accept > len(pre) / 2:
        return {**base, "decision": "rejected", "group": None}
    groups = info["groups"]
    # Each witness implementation votes for its own output; each witness property set that took part votes
    # for every output it approves. A property set that approves several outputs adds to each of them, so it
    # narrows the field without changing the lead between outputs it cannot tell apart.
    impl = [len(g["members"]) for g in groups]
    votes = [len(g["members"]) + len(g.get("sets") or []) for g in groups]
    voters = sum(impl) + len(info.get("set_voters") or [])
    base["votes"] = votes
    base["voters"] = voters
    if voters == 0 or not groups or max(votes) == 0:
        return {**base, "decision": "ask", "group": None, "margin": None}
    order = sorted(range(len(groups)), key=lambda i: (-votes[i], -impl[i], i))
    runner_up = votes[order[1]] if len(order) > 1 else 0
    margin = (votes[order[0]] - runner_up) / voters
    base["margin"] = round(margin, 4)
    if margin >= tau - 1e-9:
        return {**base, "decision": "witnesses", "group": order[0]}
    return {**base, "decision": "ask", "group": None}


def _key(task_id: str, input_repr: str) -> str:
    return task_id + "|" + input_repr


def _ask(task: dict, prompt: str, info: dict, d: dict) -> dict | None:
    """Show the task, input and witness outputs; return a label or None if the user skipped."""
    print("\n" + "=" * 78)
    print(f"{task['id']}: witnesses are not decisive (margin {d.get('margin')}, tau {d['tau']})")
    print(prompt.rstrip())
    print("-" * 78)
    print("input:", info["args_repr"][:1000])
    print(f"preconditions accepting it: {d['pre_accept']}/{d['pre_total']}")
    for i, g in enumerate(info["groups"]):
        who = ", ".join(g["members"]) or "no witness implementation"
        sets = f"; property sets approving: {', '.join(g['sets'])}" if g.get("sets") else ""
        print(f"  [{i}] {g['repr']}    <- {who}{sets}")
    for w in info["witnesses"]:
        if w["kind"] != "ok":
            print(f"  (no vote) {w['name']}: {w['kind']} {w['repr']}")
    for c in info["cand"]:
        print(f"  program under test {c['id']}: {c['repr']}")
    while True:
        a = input("which output is correct? number, 'r' = invalid input, 's' = skip: ").strip().lower()
        if a == "r":
            return {"reject": True}
        if a == "s":
            return None
        if a.isdigit() and int(a) < len(info["groups"]):
            return {"y_star": info["groups"][int(a)]["repr"]}


def vote(tasks: list[dict], rows: list[dict], mutants: list[dict], tau: float = 0.5,
         labels: dict | None = None, interactive: bool = True, timeout: float = 120,
         workers: int = MAX_CONCURRENT) -> list[dict]:
    """-> one record per distinct (task, failing input), with the decision, y* and per-candidate verdicts."""
    labels = labels if labels is not None else {}
    tmap = {t["id"]: t for t in tasks}
    src = dict(private.load_canonical(private.source_of_rows(mutants)))   # trusted code only: agents never get this
    prompt_of = {}
    for m in mutants:
        prompt_of[m["task_id"]] = m["prompt"]
        src[m["id"]] = source_of(m)

    # The unit voted on is a *call*: an input the program was actually run on inside the failing property run
    # (a metamorphic property calls the program on inputs it derives from its own arguments).
    inputs = defaultdict(lambda: {"cands": set(), "props": defaultdict(set)})
    failed = [r for r in rows if r["status"] == "failed" and (r.get("calls") or r.get("input_repr"))]

    # First: was the input the *generator* produced for the property valid at all? If most property sets'
    # preconditions reject it, the failing run says nothing about the program or the property: the property
    # set that generated it (precondition too lax, or generator off-spec) is at fault. Such runs are set
    # aside before any witness is run or any user is asked.
    def probe_pre(key):
        tid, rep = key
        data = {"entry_point": tmap[tid]["entry_point"], "args_repr": rep, "call_timeout": 2.0, "pre_only": True,
                "propsets": [{"name": p["name"], "precondition": p["precondition"], "generator": p.get("generator") or ""}
                             for p in tmap[tid]["propertySets"]]}
        res = run_code(_SCRIPT.replace("__DATA__", repr(json.dumps(data))), timeout=timeout)
        try:
            return json.loads(res["stdout"].strip().splitlines()[-1])["pre"]
        except (IndexError, ValueError, KeyError):
            return None

    arg_keys = sorted({(r["task_id"], r["input_repr"]) for r in failed if r.get("input_repr") and r["task_id"] in tmap})
    with ThreadPoolExecutor(max(1, workers)) as ex:
        arg_pre = dict(zip(arg_keys, ex.map(probe_pre, arg_keys)))
    bad_args = {k: pre for k, pre in arg_pre.items() if pre and sum(not p["accept"] for p in pre) > len(pre) / 2}
    judged = [r for r in failed if (r["task_id"], r.get("input_repr")) not in bad_args]
    for r in judged:
        for rep in _calls(r):
            e = inputs[(r["task_id"], rep)]
            e["cands"].add(r["candidate"])
            e["props"][r["candidate"]].add(f"{r['propset']}/{r['property']}")

    def probe(item):
        (tid, rep), e = item
        t = tmap[tid]
        data = {"entry_point": t["entry_point"], "args_repr": rep, "call_timeout": 2.0,
                "propsets": [{"name": p["name"], "precondition": p["precondition"], "generator": p.get("generator") or "",
                              "properties": p.get("properties") or []}
                             for p in t["propertySets"]],
                "witnesses": [{"name": w["name"], "code": w["code"]} for w in t.get("implementations") or []],
                "candidates": [{"id": c, "code": src[c]} for c in sorted(e["cands"])]}
        err = None
        for attempt in (1, 2):   # a sandbox failure is retried once before it is recorded
            res = run_code(_SCRIPT.replace("__DATA__", repr(json.dumps(data))), timeout=timeout)
            try:
                info = json.loads(res["stdout"].strip().splitlines()[-1])
            except (IndexError, ValueError):
                err = {"cause": ("timeout" if res.get("timed_out") else "crash" if res.get("exit_code") else "unparsable output"),
                       "exit_code": res.get("exit_code"), "timed_out": res.get("timed_out"), "duration": res.get("duration"),
                       "attempts": attempt, "stderr_tail": (res.get("stderr") or "").strip()[-300:],
                       "stdout_tail": (res.get("stdout") or "").strip()[-200:]}
                continue
            info["args_repr"] = rep
            return item, info
        return item, err

    items = [(k, v) for k, v in inputs.items() if k[0] in tmap and all(c in src for c in v["cands"])]
    with ThreadPoolExecutor(max(1, workers)) as ex:
        probed = list(ex.map(probe, items))

    out = []
    for (item, info) in probed:
        (tid, rep), e = item
        rec = {"type": "call", "task_id": tid, "input": rep[:300], "input_repr": rep, "tau": tau,
               "candidates": sorted(e["cands"])}
        if "cause" in info:   # the probe failed: keep why, and never ask the user about it
            out.append({**rec, "decision": "error", "y_star": None, "error": info}); continue
        d = decide(info, tau)
        rec.update({k: d[k] for k in ("pre_accept", "pre_total", "voters") if k in d}, margin=d.get("margin"))
        rec["witness_outputs"] = {g["repr"]: g["members"] for g in info["groups"]}   # includes program-only outputs ([])
        rec["set_votes"] = {g["repr"]: g.get("sets") or [] for g in info["groups"]}
        rec["set_voters"] = info.get("set_voters") or []
        y = None
        if d["decision"] == "rejected":
            rec["decision"] = "rejected"
        elif d["decision"] == "witnesses":
            rec["decision"], y = "accepted_by_witnesses", info["groups"][d["group"]]["repr"]
        else:
            lab = labels.get(_key(tid, rep))
            if lab is None and interactive:
                lab = _ask(tmap[tid], prompt_of.get(tid, ""), info, {**d, "pre_accept": d["pre_accept"]})
                if lab is not None:
                    labels[_key(tid, rep)] = lab
            if lab is None:
                rec["decision"] = "pending"
            elif lab.get("reject"):
                rec["decision"] = "rejected_by_user"
            else:
                rec["decision"], y = "accepted_by_user", lab["y_star"]
        rec["y_star"] = y
        rec["y_star_full"] = next((g.get("full") for g in info["groups"] if g["repr"] == y), None) if y is not None else None
        verdicts = {}
        for c in info["cand"]:
            if rec["decision"] in ("rejected", "rejected_by_user"):
                v = "dismissed"
            elif y is None:
                v = "unresolved"
            else:
                gi = next((i for i, g in enumerate(info["groups"]) if g["repr"] == y), None)
                v = "agrees" if gi is not None and c["group"] == gi else "bug"
            verdicts[c["id"]] = {"verdict": v, "output": c["repr"], "properties": sorted(e["props"][c["id"]])}
        rec["verdicts"] = verdicts
        out.append(rec)
    # One verdict per failing property run, from the verdicts of the calls it made:
    #   bug             some call returned something other than y*            -> the program is wrong
    #   probe_error     no bug found but the sandbox could not evaluate some call (cause in the call record)
    #   unresolved      no bug found but some call has no y*
    #   dismissed       no bug found but some call was an invalid input        -> the property built an invalid input
    #   property_wrong  every call was valid and returned y*, yet the property raised -> the property is wrong
    for (tid, rep), pre in sorted(bad_args.items()):
        out.append({"type": "input", "task_id": tid, "input": rep[:300], "input_repr": rep, "decision": "rejected",
                    "pre_accept": sum(p["accept"] for p in pre), "pre_total": len(pre),
                    "accepting": [p["name"] for p in pre if p["accept"]], "rejecting": [p["name"] for p in pre if not p["accept"]]})
    by_call = {(r["task_id"], r["input_repr"]): r for r in out if r.get("verdicts")}
    errored = {(r["task_id"], r["input_repr"]) for r in out if r.get("decision") == "error"}
    for r in failed:
        if r["task_id"] not in tmap:
            continue
        if (r["task_id"], r.get("input_repr")) in bad_args:
            pre = bad_args[(r["task_id"], r["input_repr"])]
            out.append({"type": "row", "task_id": r["task_id"], "candidate": r["candidate"], "propset": r["propset"],
                        "property": r["property"], "input_repr": r["input_repr"], "verdict": "generator_wrong",
                        "generator": r["propset"], "accepting": [p["name"] for p in pre if p["accept"]], "calls": []})
            continue
        calls = []
        for rep in _calls(r):
            v = (by_call.get((r["task_id"], rep)) or {}).get("verdicts", {}).get(r["candidate"])
            calls.append({"input": rep[:300], "input_repr": rep,
                          "verdict": v["verdict"] if v else "probe_error" if (r["task_id"], rep) in errored else "unresolved"})
        kinds = {c["verdict"] for c in calls}
        verdict = ("bug" if "bug" in kinds else "probe_error" if "probe_error" in kinds
                   else "unresolved" if "unresolved" in kinds or not kinds
                   else "dismissed" if "dismissed" in kinds else "property_wrong")
        out.append({"type": "row", "task_id": r["task_id"], "candidate": r["candidate"], "propset": r["propset"],
                    "property": r["property"], "input_repr": r.get("input_repr"), "verdict": verdict, "calls": calls})
    return out


def _calls(row: dict) -> list[str]:
    """The program inputs of a failing row (rows from before call logging fall back to the property's arguments)."""
    return list(dict.fromkeys(row.get("calls") or ([row["input_repr"]] if row.get("input_repr") else [])))


def summarize(recs: list[dict]) -> str:
    calls = [r for r in recs if r.get("type", "call") == "call"]
    rows = [r for r in recs if r.get("type") == "row"]
    lines = [f"distinct failing calls (program inputs): {len(calls)}"]
    by = defaultdict(int)
    for r in calls:
        by[r["decision"]] += 1
    lines.append("decisions: " + ", ".join(f"{k}={v}" for k, v in sorted(by.items())))
    lines.append(f"failing property runs: {len(rows)}")
    for k in ("bug", "property_wrong", "generator_wrong", "dismissed", "unresolved", "probe_error"):
        sel = [r for r in rows if r["verdict"] == k]
        if sel:
            names = sorted({r["candidate"] if k == "bug" else f"{r['task_id']}::{r['generator']}" if k == "generator_wrong"
                            else f"{r['task_id']}::{r['property']}" for r in sel})
            what = ("programs" if k == "bug" else "properties" if k == "property_wrong"
                    else "property sets" if k == "generator_wrong" else "candidate/property pairs")
            lines.append(f"  {k}: {len(sel)} runs; {len(names)} {what}, e.g. {', '.join(names[:8])}")
    for r in calls:
        if r["decision"] == "error":
            e = r.get("error") or {}
            lines.append(f"  probe error on {r['task_id']} {r['input_repr'][:60]}: {e.get('cause', '?')} "
                         f"(exit {e.get('exit_code')}, {e.get('attempts', '?')} attempts)")
    lines.append(f"candidates with a confirmed bug: {len({r['candidate'] for r in rows if r['verdict'] == 'bug'})}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("witnesses", help="workflow output JSON (list of tasks)")
    ap.add_argument("rows", help="harness --out JSONL")
    ap.add_argument("--source", default=private.DEFAULT_SOURCE, choices=list(private.SOURCES), help="bug source (default humanevalplus)")
    ap.add_argument("--mutants", help="public bugs file (default: the source's own)")
    ap.add_argument("--tau", type=float, default=0.5, help="required lead of the top witness output over the runner-up")
    ap.add_argument("--labels", default="data/labels.json", help="saved human answers (read and updated)")
    ap.add_argument("--out", help="write the voting records (one per failing call, one per failing property run) here")
    ap.add_argument("--no-ask", action="store_true", help="never prompt; undecided inputs stay pending")
    a = ap.parse_args()
    tasks = json.loads(Path(a.witnesses).read_text())
    rows = [json.loads(l) for l in Path(a.rows).read_text().splitlines() if l.strip()]
    mutants = [json.loads(l) for l in Path(a.mutants or private.public_path(a.source)).read_text().splitlines() if l.strip()]
    lp = Path(a.labels)
    labels = json.loads(lp.read_text()) if lp.exists() else {}
    try:
        recs = vote(tasks, rows, mutants, a.tau, labels, interactive=not a.no_ask and sys.stdin.isatty())
    except SandboxUnavailable as e:
        sys.exit(f"sandbox unavailable: {e}")
    if labels:
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps(labels, indent=1))
    if a.out:
        Path(a.out).write_text("".join(json.dumps(r) + "\n" for r in recs))
    print(summarize(recs))
    pend = [r for r in recs if r.get("decision") == "pending"]
    if pend:
        print(f"\n{len(pend)} inputs need a human answer: rerun in a terminal, or add them to {a.labels} as "
              '{"<task_id>|<input_repr>": {"y_star": "<one of the witness output reprs>"} or {"reject": true}}')


if __name__ == "__main__":
    main()
