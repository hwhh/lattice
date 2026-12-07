"""Load a plan's breakdown (a markdown plan file) into a Lattice database as backlog issues.

One project, one parent issue per milestone, one issue per item under it, one dependency per "Depends on" entry.
Issues get no stage, so no worker claims them. Anything outside the format is refused, naming the line.
"""

import argparse
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from lattice.domain.graph import Dependency, GraphIssue, WorkGraph
from lattice.state.database import open_db
from lattice.state.dependencies import insert_dependency
from lattice.state.issues import assert_acyclic, insert_issue
from lattice.state.projects import insert_project
from lattice.state.workflow import Context, write

START, END = "<!-- breakdown:start -->", "<!-- breakdown:end -->"
MILESTONE = re.compile(r"^## (.+)$")
ITEM = re.compile(r"^### ([A-Z]+-\d+) (.+)$")
DEPENDS = re.compile(r"^\*\*Depends on:\*\* (.+)$")


@dataclass
class Item:
    key: str
    title: str
    lines: list[str] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)


@dataclass
class Milestone:
    title: str
    items: list[Item] = field(default_factory=list)


def breakdown_lines(text: str) -> list[str]:
    if START not in text or END not in text:
        raise SystemExit(f"error: the file needs {START} and {END}")
    return text.split(START, 1)[1].split(END, 1)[0].splitlines()


def parse(lines: list[str]) -> list[Milestone]:
    milestones: list[Milestone] = []
    for number, line in enumerate(lines, 1):
        if heading := MILESTONE.match(line):
            milestones.append(Milestone(heading[1]))
            continue
        if item := ITEM.match(line):
            if not milestones:
                raise SystemExit(f"error: breakdown line {number}: an item before any milestone")
            milestones[-1].items.append(Item(item[1], item[2]))
            continue
        if line.startswith("#"):
            raise SystemExit(f"error: breakdown line {number}: a heading outside the format")
        if not milestones or not milestones[-1].items:
            if line.strip():
                raise SystemExit(f"error: breakdown line {number}: text outside an item")
            continue
        current = milestones[-1].items[-1]
        depends = DEPENDS.match(line)
        if depends and current.depends:
            raise SystemExit(f"error: breakdown line {number}: a second Depends on line in {current.key}")
        if depends:
            current.depends = [key.strip() for key in depends[1].split(",")]
        current.lines.append(line)
    return milestones


def check_graph(milestones: list[Milestone]) -> None:
    """Refuse duplicate keys, undefined dependencies and cycles before anything is written."""
    items = [item for milestone in milestones for item in milestone.items]
    duplicates = sorted(key for key, count in Counter(item.key for item in items).items() if count > 1)
    if duplicates:
        raise SystemExit(f"error: item keys defined twice: {', '.join(duplicates)}")
    keys = {item.key for item in items}
    for item in items:
        missing = [key for key in item.depends if key not in keys]
        if missing:
            raise SystemExit(f"error: {item.key} depends on undefined {', '.join(missing)}")
    nodes = [GraphIssue(item.key, None, "backlog", item.key, None) for item in items]
    edges = [Dependency(item.key, blocker) for item in items for blocker in item.depends]
    cycle = WorkGraph(nodes, edges).find_cycle()
    if cycle:
        raise SystemExit(f"error: dependency cycle: {' -> '.join(cycle)}")


def load(ctx: Context, milestones: list[Milestone], name: str, key: str) -> dict[str, str]:
    """Write the whole plan in one transaction, so a failure anywhere writes nothing."""
    return write(ctx, lambda tx: insert_plan(tx, milestones, name, key))


def insert_plan(tx: Context, milestones: list[Milestone], name: str, key: str) -> dict[str, str]:
    project = insert_project(tx, {"name": name, "key": key})
    ids: dict[str, str] = {}
    for milestone in milestones:
        parent = insert_issue(tx, {"projectId": project["id"], "title": milestone.title, "status": "backlog"})
        ids.update(insert_items(tx, parent["id"], milestone.items))
    for item in (item for milestone in milestones for item in milestone.items):
        for blocker in item.depends:
            insert_dependency(tx, ids[item.key], ids[blocker])
    assert_acyclic(tx)
    return ids


def insert_items(tx: Context, parent_id: str, items: list[Item]) -> dict[str, str]:
    return {item.key: insert_issue(tx, {
        "parentId": parent_id, "title": f"{item.key} {item.title}",
        "description": "\n".join(item.lines).strip(), "status": "backlog",
    })["id"] for item in items}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="path to the Lattice database")
    parser.add_argument("--name", default="Lattice core", help="project name")
    parser.add_argument("--key", default="CORE", help="project key")
    parser.add_argument("plan", type=Path, help="the plan's Markdown file")
    args = parser.parse_args()
    milestones = parse(breakdown_lines(args.plan.read_text(encoding="utf-8")))
    check_graph(milestones)
    if not Path(args.db).is_file():
        raise SystemExit("error: --db: no database here; run init first")
    db = open_db(args.db)
    ctx = Context(db, lambda: datetime.now(UTC), "owner")
    ids = load(ctx, milestones, args.name, args.key)
    print(f"{args.key}: {len(milestones)} milestones, {len(ids)} items")


if __name__ == "__main__":
    main()
