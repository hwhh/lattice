"""The review workflow's Actions run and job, alongside the normal process-boundary gh fixture."""

from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sys

import fake_gh

RUN = 81
REPO = 413


def main(argv):
    path = Path(sys.argv[0] + ".json")
    state = json.loads(path.read_text())
    if argv[:2] == ["pr", "view"] and "statusCheckRollup" in argv[-1]:
        if argv[argv.index("--repo") + 1] != f"github.com/{fake_gh.served(state)}":
            return fake_gh.fail("review read used the wrong host")
        pr = state["prs"][0]
        head = fake_gh.head_of(state, pr)
        if state.get("hosted_fixture", {}).get("moved"):
            state["rollup_reads"] = state.get("rollup_reads", 0) + 1
            path.write_text(json.dumps(state))
            if state["rollup_reads"] > 1:
                head = "0" * 40
        job = 800 + state.get("attempt", 1)
        print(json.dumps({"state": pr["state"], "headRefOid": head, "baseRefName": pr["base"], "isCrossRepository": pr.get("fork", False),
                          "statusCheckRollup": [{"name": "ci / review", "workflowName": "review",
                                                "detailsUrl": f"https://github.com/{fake_gh.served(state)}/actions/runs/{RUN}/job/{job}"}]}))
        return 0
    if argv[:1] != ["api"] or len(argv) < 2:
        return fake_gh.main(argv)
    repo = fake_gh.served(state)
    prefix = f"repos/{repo}/actions"
    attempt = state.get("attempt", 1)
    job = 800 + attempt
    jobs = f"{prefix}/runs/{RUN}/attempts/{attempt}/jobs?per_page=100"
    if argv[1] not in (f"{prefix}/runs/{RUN}", jobs, f"{prefix}/jobs/{job}/rerun"):
        return fake_gh.main(argv)
    pr = state["prs"][0]
    received = pr["reviews"][0]
    head = received["commit_id"]
    knobs = state.get("hosted_fixture", {})
    if "--hostname" not in argv or argv[argv.index("--hostname") + 1] != "github.com":
        return fake_gh.fail("review Actions request used the wrong host")
    if argv == ["api", f"{prefix}/jobs/{job}/rerun", "--hostname", "github.com", "-X", "POST"]:
        state["attempt"] = attempt + 1
        state.setdefault("woken_jobs", []).append(job)
        path.write_text(json.dumps(state))
        return 0
    if argv[1] == f"{prefix}/runs/{RUN}":
        stamp = datetime.fromisoformat(received["submitted_at"]) + timedelta(seconds=-1 if attempt == 1 else 1)
        pull = {"number": pr["number"], "head": {"sha": head, "repo": {"id": REPO}}, "base": {"ref": "main", "repo": {"id": REPO}}}
        print(json.dumps({"id": RUN, "run_attempt": attempt, "status": "completed", "conclusion": "success",
                          "run_started_at": stamp.isoformat(), "path": ".github/workflows/review.yml",
                          "event": "pull_request_target", "head_sha": head, "repository": {"id": REPO, "private": True, "full_name": repo},
                          "pull_requests": [] if pr["state"] == "MERGED" else [pull], **knobs.get("run", {})}))
        return 0
    line = received["body"].split("\n")[1] + "\n"
    digest = sha256(line.encode("ascii")).hexdigest()
    marked = [{"name": f"Lattice assignment {digest}", "status": "completed", "conclusion": "success"}]
    steps = marked if attempt > 1 else []
    review = {"id": job, "name": "ci / review", "run_id": RUN, "run_attempt": attempt, "head_sha": head,
              "status": "completed", "conclusion": "success", "steps": steps, **knobs.get("job", {})}
    all_jobs = [review, *knobs.get("other_jobs", [])]
    return finish_jobs(path, state, all_jobs)


def finish_jobs(path, state, all_jobs):
    knobs = state.get("hosted_fixture", {})
    if knobs.get("queue_next"):
        state["attempt"] = state.get("attempt", 1) + 1
        knobs["run"] = {"status": "queued", "conclusion": None}
        path.write_text(json.dumps(state))
    print(json.dumps({"total_count": len(all_jobs), "jobs": all_jobs}))
    return 0
