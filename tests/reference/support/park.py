"""The worker's park probe in the merge proof's world: the fake GitHub changing between runs, and a park that stays."""

import json
from pathlib import Path

from http_oracle import require
from support.worker_world import require_exit

def set_gh(world, **merge):
    """The fake GitHub changes between worker runs: the gate turns green unless told otherwise."""
    path = Path(f"{world.gh}.json")
    state = json.loads(path.read_text())
    state["merge"] = {**state["merge"], "controller_runs": {}, **merge}
    path.write_text(json.dumps(state))


def stays(root, name, expect=""):
    """A worker run that leaves the issue parked at stage merge, printing no `requeued`, and `expect` when given."""
    result = root.worker()
    require_exit(result, 0, name)
    require("requeued" not in result.stdout and expect in result.stdout, f"{name}: the worker printed {result.stdout!r}")
    require("stage: merge" in root.show() and root.identifier in root.run("list", "--parked").stdout, f"{name}: not parked: {root.show()!r}")
    require(root.claims()[-1][:2] == ("released", "owner"), f"{name}: claims {root.claims()}")
    require(not list(root.path.glob("eval/evidence/parks/probe-*")), f"{name}: the probe wrote a record for a park it did not requeue")
    return result
