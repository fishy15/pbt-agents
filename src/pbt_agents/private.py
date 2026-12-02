"""Keep the canonical solutions (and anything that reveals them) out of reach of the agents.

The mutants file that agents' tooling reads (`data/humanevalplus_mutants.jsonl`, the "public" file)
holds only `id`, `task_id`, `prompt`, `entry_point` and `mutated_solution`. The canonical solution and
the fields that give away the fix (`canonical_solution`, `operator`, `description`, `line`,
`original_snippet`, `mutated_snippet`, `failure_*`) live in a private file outside the project:

    $PBT_PRIVATE_DIR/mutants_full.jsonl      (default ~/.cache/pbt-agents)

Only trusted, non-agent code reads it: the harness (to sanity-check the canonical solution), the vote
(to label a canonical failure) and `repair evaluate` (to score repairs against the held-out original).

    uv run python -m pbt_agents.private split [PUBLIC_FILE] [--source humanevalplus|humanevalpack]
    uv run python -m pbt_agents.private status        # is each private file there? (prints no content)

Every bug source keeps its own public file, private file and run directory; nothing is shared between them
(see SOURCES). A row's source is read from its id (`HumanEval/3/mut0` -> humanevalplus,
`HumanEval/3/pack0` -> humanevalpack), so code that holds the programs under test finds the right canonical file.

`mutate` calls split itself. Splitting an already-split file does nothing.
`.claude/settings.json` also denies the agents read access to the private directory and to the places
the dataset is cached; that is a guardrail rather than a sandbox, since a shell can still go looking.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

PUBLIC_FIELDS = ("id", "task_id", "prompt", "entry_point", "mutated_solution")

DEFAULT_SOURCE = "humanevalplus"
SOURCES = {   # name -> public file (what agents' tooling reads), private file name, id marker (`<task>/<marker><k>`)
    "humanevalplus": {"public": "data/humanevalplus_mutants.jsonl", "private": "mutants_full.jsonl", "marker": "mut",
                      "runs": "data/runs"},
    "humanevalpack": {"public": "data/humanevalpack_bugs.jsonl", "private": "humanevalpack_full.jsonl", "marker": "pack",
                      "runs": "data/runs/humanevalpack"},
}


def check_source(source: str) -> str:
    if source not in SOURCES:
        sys.exit(f"unknown source {source!r}; choose from {', '.join(SOURCES)}")
    return source


def public_path(source: str = DEFAULT_SOURCE) -> str:
    return SOURCES[check_source(source)]["public"]


def source_of_id(row_id: str) -> str:
    """The bug source of a program id such as `HumanEval/3/mut0` or `HumanEval/3/pack0`."""
    tail = row_id.rsplit("/", 1)[-1]
    for name, s in SOURCES.items():
        if re.fullmatch(rf"{s['marker']}\d+", tail):
            return name
    return DEFAULT_SOURCE


def source_of_rows(rows: list[dict]) -> str:
    """The one source all `rows` (mutants / programs) come from; exits if they mix sources."""
    found = {source_of_id(r["id"]) for r in rows}
    if len(found) > 1:
        sys.exit(f"rows from different bug sources ({', '.join(sorted(found))}); run them separately")
    return found.pop() if found else DEFAULT_SOURCE


def task_of(row_id: str) -> str:
    """`HumanEval/3/mut0` -> `HumanEval/3`."""
    return row_id.rsplit("/", 1)[0]


def private_dir() -> Path:
    return Path(os.environ.get("PBT_PRIVATE_DIR", "~/.cache/pbt-agents")).expanduser()


def full_path(source: str = DEFAULT_SOURCE) -> Path:
    return private_dir() / SOURCES[check_source(source)]["private"]


def split(public: Path, source: str = DEFAULT_SOURCE) -> int:
    """Move the sensitive fields of `public` to the source's private file; rewrite `public` without them."""
    rows = [json.loads(l) for l in Path(public).read_text().splitlines() if l.strip()]
    if not rows or all("canonical_solution" not in r for r in rows):
        return 0
    if source_of_rows(rows) != source:
        sys.exit(f"{public} holds {source_of_rows(rows)} rows, not {source}")
    fp = full_path(source)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    fp.chmod(0o600)
    Path(public).write_text("".join(json.dumps({k: r[k] for k in PUBLIC_FIELDS}) + "\n" for r in rows))
    return len(rows)


def load_full(source: str = DEFAULT_SOURCE) -> list[dict]:
    fp = full_path(source)
    return [json.loads(l) for l in fp.read_text().splitlines() if l.strip()] if fp.exists() else []


def load_canonical(source: str = DEFAULT_SOURCE) -> dict[str, str]:
    """-> {task_id: full canonical source (prompt + solution)} of one source; empty if its private file is missing."""
    return {r["task_id"]: r["prompt"] + r["canonical_solution"] for r in load_full(source)}


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "status":   # existence only; never prints any content
        for name in SOURCES:
            n = len(load_full(name))
            print(f"{name}: private canonical file {'present, %d rows' % n if n else 'MISSING'}")
        return
    if not args or args[0] != "split":
        sys.exit(__doc__)
    rest, source = args[1:], DEFAULT_SOURCE
    if "--source" in rest:
        i = rest.index("--source")
        source = check_source(rest[i + 1])
        rest = rest[:i] + rest[i + 2:]
    path = Path(rest[0] if rest else public_path(source))
    n = split(path, source)
    print(f"split {n} rows ({source}): public {path}, private {full_path(source)}" if n else f"{path} has nothing to split")


if __name__ == "__main__":
    main()
