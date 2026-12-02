"""The verdict log: every settled verdict of the repair loop, which all later repairs must respect.

The loop (see `pbt_agents.pipeline`) records the vote of every iteration here, one log per chunk
(`verdict_log.json`). Witnesses never change inside the loop, so a verdict stays true for the rest
of the run, and every later repair is checked against all of them (`repair check` / `evaluate`):

  settled       a program input x and its consensus output y* (witnesses or the user)
                -> a later program repair of that task must return y* on x;
                   a later precondition repair must still accept x
  invalid       an input most property sets' preconditions (or the user) ruled outside the spec
                -> a later precondition repair must reject it
  valid         property arguments that passed the precondition vote
                -> a later precondition repair must still accept them
  accepted_run  a property run on which the program was right on every call (property_wrong), with a
                witness that behaves that way -> a later repair of that property must pass on it
  caught        a property run on which a program's output was ruled wrong (bug); the program's source at
                that time is kept -> a later repair of that property must still reject it, and a later
                repair of the property set that generated it must still catch that program

This blocks laundering (a property repair cannot accept behaviour the consensus already ruled
wrong) and stops the code and the tests from undoing each other's fixes across iterations.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

MAX_VALID = 200   # per task: the most recent property-argument inputs kept as `valid`


def load(path) -> dict:
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else {"entries": []}


def save(path, log: dict) -> None:
    Path(path).write_text(json.dumps(log, indent=1))


def _key(e: dict) -> tuple:
    k = e["kind"]
    if k in ("valid", "invalid"):
        return ("validity", e["task_id"], e["input_repr"])
    if k == "settled":
        return (k, e["task_id"], e["input_repr"])
    if k == "accepted_run":
        return (k, e["task_id"], e["property"], e["input_repr"])
    return (k, e["task_id"], e["property"], e["propset"], e["input_repr"], e["program"],
            hashlib.sha1(e["code"].encode()).hexdigest())


def entries_from_votes(votes: list[dict], programs: list[dict]) -> list[dict]:
    """The verdicts one vote settled (see the module docstring for what each kind means)."""
    from pbt_agents.harness import source_of
    src = {p["id"]: source_of(p) for p in programs}
    calls = {(v["task_id"], v["input_repr"]): v for v in votes if v.get("type", "call") == "call"}
    out = []
    for v in calls.values():
        d = v.get("decision")
        if d in ("accepted_by_witnesses", "accepted_by_user") and v.get("y_star") is not None:
            members = (v.get("witness_outputs") or {}).get(v["y_star"]) or []
            if members or v.get("y_star_full") is not None:
                out.append({"kind": "settled", "task_id": v["task_id"], "input_repr": v["input_repr"], "y_star": v["y_star"],
                            "y_star_full": v.get("y_star_full"), "witness": members[0] if members else None})
        elif d in ("rejected", "rejected_by_user"):
            out.append({"kind": "invalid", "task_id": v["task_id"], "input_repr": v["input_repr"]})
    for v in votes:
        if v.get("type") == "input" and v.get("decision") == "rejected":
            out.append({"kind": "invalid", "task_id": v["task_id"], "input_repr": v["input_repr"]})
    for r in votes:
        if r.get("type") != "row" or not r.get("input_repr") or r["verdict"] == "generator_wrong":
            continue
        tid = r["task_id"]
        out.append({"kind": "valid", "task_id": tid, "input_repr": r["input_repr"]})
        if r["verdict"] == "bug" and r["candidate"] in src:
            out.append({"kind": "caught", "task_id": tid, "property": r["property"], "propset": r["propset"],
                        "input_repr": r["input_repr"], "program": r["candidate"], "code": src[r["candidate"]]})
        elif r["verdict"] == "property_wrong":
            common = None
            for c in r.get("calls") or []:
                v = calls.get((tid, c.get("input_repr"))) or next(
                    (x for k, x in calls.items() if k[0] == tid and k[1][:300] == c["input"]), None)
                if v is None or v.get("y_star") is None:
                    common = set(); break
                members = set((v.get("witness_outputs") or {}).get(v["y_star"]) or [])
                common = members if common is None else common & members
            if common:
                out.append({"kind": "accepted_run", "task_id": tid, "property": r["property"],
                            "input_repr": r["input_repr"], "witness": sorted(common)[0]})
    return out


def record(log: dict, iteration: int, votes: list[dict], programs: list[dict]) -> dict:
    """Add one iteration's verdicts. Anything this iteration recorded before is dropped first, so a revote
    is idempotent. A verdict already in the log keeps its original entry; a changed verdict on the same
    input (valid <-> invalid, or a different y*) replaces it. -> {kind: entries added or changed}"""
    by_key = {_key(e): e for e in log["entries"] if e.get("iter") != iteration}
    added = {}
    for e in entries_from_votes(votes, programs):
        e["iter"] = iteration
        k, old = _key(e), by_key.get(_key(e))
        if old is None or old["kind"] != e["kind"] or (e["kind"] == "settled" and old.get("y_star") != e["y_star"]):
            by_key[k] = e
            added[e["kind"]] = added.get(e["kind"], 0) + 1
    log["entries"] = list(by_key.values())
    return added


def summary(log: dict) -> str:
    n = {}
    for e in log["entries"]:
        n[e["kind"]] = n.get(e["kind"], 0) + 1
    return ", ".join(f"{k}={v}" for k, v in sorted(n.items())) or "empty"


# --------------------------------------------------------------------------- constraints for repair jobs

def _of(log: dict, task_id: str, kind: str) -> list[dict]:
    return [e for e in log["entries"] if e["task_id"] == task_id and e["kind"] == kind]


def program_constraints(log: dict, task_id: str) -> dict:
    """A program repair must return y* on every settled input of its task."""
    return {"cases": [{"input_repr": e["input_repr"], "expected": e["y_star"], "expected_full": e.get("y_star_full"),
                       "witness": e.get("witness"), "iter": e.get("iter")} for e in _of(log, task_id, "settled")]}


def property_constraints(log: dict, task_id: str, prop: str) -> dict:
    """A repair of property `prop` must pass on its accepted runs and still reject the programs it caught."""
    return {"cases": [{"input_repr": e["input_repr"], "witness": e["witness"], "iter": e.get("iter")}
                      for e in _of(log, task_id, "accepted_run") if e["property"] == prop],
            "must_fail": [{"id": e["program"], "code": e["code"], "input_repr": e["input_repr"], "iter": e.get("iter")}
                          for e in _of(log, task_id, "caught") if e["property"] == prop]}


def generator_constraints(log: dict, task_id: str, propset: str) -> dict:
    """A repair of property set `propset` must reject the invalid inputs, accept the valid ones, and keep
    catching the programs it caught."""
    valid = [e["input_repr"] for e in _of(log, task_id, "valid")][-MAX_VALID:]
    valid += [e["input_repr"] for e in _of(log, task_id, "settled")]
    catch = {}
    for e in _of(log, task_id, "caught"):
        if e["propset"] == propset:
            catch.setdefault((e["program"], e["code"]), {"id": e["program"], "code": e["code"], "iter": e.get("iter")})
    return {"invalid": [e["input_repr"] for e in _of(log, task_id, "invalid")],
            "valid": list(dict.fromkeys(valid)), "must_catch": list(catch.values())}
