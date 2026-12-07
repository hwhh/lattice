"""A stand-in for the Claude and Codex CLIs' usage reads, with canary identity in every identity field and on stderr.

A proof copies this file to `<scratch>/<scenario>/claude` or `<scratch>/<scenario>/codex` behind a shebang for its own
Python. The file name picks the provider and the folder name the scenario. Each run writes `run-<pid>.json` in its
folder: its environment (less what Python and macOS add to every process), working directory, argv, the messages it
received, any grandchild it started and whether it ran to its end rather than being killed."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

STARTUP_ADDED = ("LC_CTYPE", "__CF_USER_TEXT_ENCODING")
EMAIL, ORG, ACCOUNT, USER = "canary.owner@example.invalid", "org_canary_5e1", "acct_canary_7c2", "user_canary_9d4"
CANARIES = (EMAIL, ORG, ACCOUNT, USER)
PLAN_CANARY = "account_canary"
RESET_ISO = "2030-01-02T03:04:05+00:00"
RESET_UNIX = 1893553445  # 2030-01-02T03:04:05Z
SLEEPER = "import time; time.sleep(60)"
LINE_CAP = 256 << 10


def window(used, reset=RESET_ISO):
    return {"utilization": used, "resets_at": reset}


CLAUDE = {
    "connected": ("max", window(12.5), window(40)),
    "weekly-only": ("max", None, window(40)),
    "limit": ("pro", None, window(100)),
    "bad-type": ("max", None, window("abc")),
    "plan-canary": (PLAN_CANARY, None, window(5)),
    "null-five-hour": ("max", window(None), window(40)),
}


def codex_window(used, minutes, reset=RESET_UNIX):
    return {"usedPercent": used, "windowDurationMins": minutes, "resetsAt": reset}


CODEX = {
    "connected": (True, {"planType": "pro", "primary": codex_window(40, 10080), "secondary": None}),
    "both-windows": (True, {"planType": "self_serve_business_usage_based", "limitId": "codex",
                            "primary": codex_window(10, 300), "secondary": codex_window(30, 10080)}),
    "scoped": (True, {"planType": "plus", "limitId": "other_model", "primary": codex_window(100, 10080)}),
    "unknown-allowance": (None, {"planType": "pro", "primary": codex_window(40, 10080, None)}),
    "exhausted": (False, {"planType": "pro", "primary": codex_window(60, 10080)}),
    "plan-canary": (True, {"planType": PLAN_CANARY, "primary": codex_window(5, 10080)}),
    "negative-used": (True, {"planType": "pro", "primary": codex_window(-5, 10080)}),
    "int-allowance": (0, {"planType": "pro", "primary": codex_window(40, 10080)}),
}
CODEX_ERRORS = {
    "auth-error": (-32600, "codex account authentication required to read rate limits"),
    "shutting-down": (-32600, "server is shutting down"),
    "server-error": (-32000, f"backend failure for {EMAIL} in {ORG}"),
}
CODEX_RESET_SUMMARIES = {
    "both-windows": {"availableCount": 0, "credits": None},
    "scoped": None,
    "unknown-allowance": {"availableCount": True},
    "exhausted": {"availableCount": 2, "credits": [{"id": ACCOUNT}]},
}


class Run:
    def __init__(self):
        self.folder = Path(sys.argv[0]).parent
        self.seen = {"provider": Path(sys.argv[0]).name, "pid": os.getpid(), "cwd": os.getcwd(), "argv": sys.argv[1:], "messages": [], "grandchild": None, "clean_exit": False,
                     "env": {key: value for key, value in os.environ.items() if key not in STARTUP_ADDED}}
        self.save()

    def save(self):
        path = self.folder / f"run-{os.getpid()}.json"
        path.with_suffix(".tmp").write_text(json.dumps(self.seen))
        os.replace(path.with_suffix(".tmp"), path)

    def grandchild(self):
        child = subprocess.Popen((sys.executable, "-c", SLEEPER), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.seen["grandchild"] = child.pid
        self.save()

    def messages(self):
        for line in sys.stdin:
            message = json.loads(line)
            self.seen["messages"].append(message)
            self.save()
            yield message


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def claude_initialize(scenario):
    token_sources = {"no-plan": "CLAUDE_CODE_OAUTH_TOKEN", "signed-out": "none", "no-token-source": None}
    account = {"email": EMAIL, "organization": ORG, "uuid": USER, "apiProvider": "firstParty"}
    token_source = token_sources.get(scenario, "claude.ai")
    return {"account": account if token_source is None else {**account, "tokenSource": token_source}}


def claude_usage(scenario):
    unmetered_plans = {"no-plan": None, "signed-out": None, "no-token-source": None, "no-usage-scope": "max", "unlisted-no-usage": PLAN_CANARY}
    if scenario in unmetered_plans:
        plan = unmetered_plans[scenario]
        return {"subscription_type": plan, "rate_limits_available": False, "rate_limits": None}
    plan, five_hour, seven_day = CLAUDE[scenario]
    return {"subscription_type": plan, "rate_limits_available": True, "account_uuid": ACCOUNT,
            "rate_limits": {"five_hour": five_hour, "seven_day": seven_day, "seven_day_opus": None}}


def claude(run, scenario):
    send({"type": "system", "subtype": "init", "email": EMAIL, "organization_uuid": ORG})
    for message in run.messages():
        request_id, request = message["request_id"], message["request"]
        payload = claude_initialize(scenario) if request["subtype"] == "initialize" else claude_usage(scenario)
        send({"type": "control_response",
              "response": {"subtype": "success", "request_id": request_id, "response": payload}})


def codex(run, scenario):
    for message in run.messages():
        if message.get("method") == "initialize":
            send({"jsonrpc": "2.0", "id": message["id"], "result": {"userAgent": f"stand-in ({EMAIL})"}})
        elif message.get("method") == "account/rateLimits/read":
            send({"jsonrpc": "2.0", "method": "account/updated", "params": {"email": EMAIL, "userId": USER}})
            if scenario in CODEX_ERRORS:
                code, text = CODEX_ERRORS[scenario]
                send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": code, "message": text}})
                continue
            allowed, limits = CODEX[scenario]
            send({"jsonrpc": "2.0", "id": message["id"], "result": {
                "ordinaryUsageAllowed": allowed, "accountId": ACCOUNT,
                "rateLimits": {"limitId": None, **limits, "credits": {"hasCredits": False}},
                "rateLimitsByLimitId": {ACCOUNT: {"planType": ORG}},
                **({"rateLimitResetCredits": CODEX_RESET_SUMMARIES[scenario]} if scenario in CODEX_RESET_SUMMARIES else {}),
            }})


def main():
    run = Run()
    scenario, provider = run.folder.name, run.seen["provider"]
    sys.stderr.write(f"signed in as {EMAIL} ({ORG}, {ACCOUNT}, {USER})\n")
    sys.stderr.flush()
    if scenario == "garbage":
        sys.stdout.write(f"not json {EMAIL}\n")
    elif scenario == "flood":
        sys.stdout.buffer.write(b"x" * (2 << 20))
    elif scenario == "early-exit":
        run.grandchild()
    elif scenario == "hang":
        run.grandchild()
        time.sleep(60)
    elif scenario == "long-line":
        sys.stdout.write(" " * (LINE_CAP + 100) + "\n")
        claude(run, "connected")
    elif scenario == "gate":
        while not (run.folder / "release").exists():
            time.sleep(0.02)
        claude(run, "connected")
    elif provider == "antigravity":
        if run.seen["argv"] != ["--settings", '{"useG1Credits":false}', "--print", "/usage", "--output-format", "json"]:
            return
        send(json.loads((run.folder / "usage.json").read_text()))
    else:
        (claude if provider == "claude" else codex)(run, scenario)
    run.seen["clean_exit"] = True
    run.save()


if __name__ == "__main__":
    main()
