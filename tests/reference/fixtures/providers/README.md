# Provider fixtures

What the real `claude`, `codex` and `gh` binaries emit, recorded for the Python agent runner and the scripted fake
binaries of the engine end-to-end run.

## Pins

- pin: claude 2.1.317
- pin: codex 0.166.0
- pin: gh 2.103.3

## Provenance

TypeScript sources are cited as `84b3d58:<path>`: the commit that added these recordings.

Claude rows used the argv and settings shape of the legacy darwin build/verify recipe as it was when recorded
(`84b3d58:dispatcher/agent.ts` `phaseArgvFor` and `guardedSettings`:
`--print --output-format stream-json --verbose --max-turns N --permission-mode dontAsk --tools Bash,Edit,Read,Write
--restricted --setting-sources user --settings <file> --strict-mcp-config --mcp-config '{"mcpServers":{}}' --add-dir
... --json-schema <{output}-wrapped schema>`, prompt on stdin, the guard hook as `/usr/bin/env PATH=/usr/bin:/bin
/bin/bash <copy of agent-guard with mode 0644>`) on a throwaway git repo, with model `haiku` (served as
`claude-haiku-5-5`) and the owner's normal login. Build keeps the session; the others pass `--no-session-persistence`.
Differences from the production recipe (the event framing is unaffected by all of them):

- The probe did not set the production environment: `CLAUDE_CONFIG_DIR` at the private config dir, the OAuth token
  variable with `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`, `XDG_RUNTIME_DIR`, the `GIT_CONFIG_*` credential-helper reset,
  `DISABLE_UPDATES`, `NODE_USE_ENV_PROXY` (`workerEnv` and `prepareEnvironment` in `84b3d58:dispatcher/agent.ts`). The
  owner's normal Claude config was the config in scope.
- The probe's settings are not production's. Production on darwin ran with Claude's Bash sandbox off (owner decision,
  `84b3d58:dispatcher/platform.ts:25`, and `84b3d58:dispatcher/README.md` "Claude's sandbox is off"). Its
  `permissions.deny` rules for build and verify (`84b3d58:dispatcher/agent.ts:44-53`, over `deniedPaths` from
  `84b3d58:dispatcher/main.ts:179`) covered the state, config, critic-profile, token, database and repos directories;
  the gh config directory was only `Edit`-denied.
- Every phase ran on a small model at medium effort, with a toy `{output: {summary, commands}}` schema in place of the
  stage schema (same `{output}` envelope).

Exit codes: observed for `claude-max-turns` (1) and `codex-exec-usage-exhausted` (1) only. Not recorded for the
build, verify and sandbox recordings (the legacy decoder treated any non-zero exit as a failed phase,
`84b3d58:dispatcher/agent.ts` `runPhase`). The synthetic rate-limit fixture mirrors a real 2.1.310 run in which
`84b3d58:dispatcher/agent.mac.ts` asserts exit code `1`.

Scrubbed everywhere: the scratch root became `/srv/agent/work`, the home directory `/srv/agent`, the username
`agent`, the git email `agent@example.invalid`; token-shaped strings would become `REDACTED` (none occurred).

| file | how recorded | binary version | date | scrubbed |
| --- | --- | --- | --- | --- |
| `claude-build-tools.jsonl` | real binary, real model: Read, Bash, Write, Edit, Bash, Bash, StructuredOutput | claude 2.1.317 | 2026-11-10 | paths, username |
| `claude-verify-bash.jsonl` | real binary, real model: two Bash calls, the second exits 3 | claude 2.1.317 | 2026-11-10 | paths, username |
| `claude-max-turns.jsonl` | real binary, real model, `--max-turns 2` | claude 2.1.317 | 2026-11-10 | paths, username |
| `claude-rate-limit-rejected.jsonl` | synthetic from the documented shape: the real init event of `claude-build-tools.jsonl`, then the rejected `rate_limit_event` and 429 `result` that `84b3d58:dispatcher/agent.mac.ts` recorded from 2.1.310 (`usageLimitOf` in `84b3d58:dispatcher/usage.ts`, `_usage_limit` in `lattice/runner/claude.py`) | claude 2.1.317 | 2026-11-10 | as the build row |
| `session-errors.jsonl` | real binary, a local stand-in for the API and a placeholder key: how a session ends when the API cannot be reached, drops the connection, refuses, or answers with an error; one case a line, with whose fault it is; events cut to the fields read or worth knowing | claude 2.1.323 | 2026-12-25 | session ids |
| `gh-pr-view.json` | real binary, read-only: `gh pr view 459 --json number,state,isDraft,mergeStateStatus,headRefOid,headRefName,baseRefName,additions,deletions,author,commits,latestReviews,reviewDecision,mergedAt,url,title,body`; values synthetic | gh 2.103.3 | 2026-11-10 | as above; logins `agent-user` |
| `gh-pr-checks.json` | real binary, read-only: `gh pr checks 450 --json name,state,bucket,link,workflow` (exit 0 with a failing check); values synthetic | gh 2.103.3 | 2026-11-10 | as above |

Deferred — not recorded (Codex is out of quota until 2026-11-15; they need working turns):
`codex-exec-command.jsonl`, `codex-exec-file-change.jsonl`, `codex-exec-sandbox-denied.jsonl`,
`codex-exec-resume.jsonl`, `codex-exec-web-search.jsonl`.

## Findings

  The sandboxed failure is not in `permission_denials`.
- Stream, `system`/`init` (first line): `session_id`, `tools` (exactly `Bash, Edit, Read, StructuredOutput, Write`),
  `mcp_servers: []`, `model`, `permissionMode`, `cwd`, `claude_code_version`, `apiKeySource`.
- Stream, Bash: an `assistant` event carries `{"type": "tool_use", "id", "name": "Bash", "input": {"command",
  "description"}}`; a later `user` event carries `{"type": "tool_result", "tool_use_id", "content", "is_error"}`,
  paired by id. Several tool_use blocks can come before their results (`claude-verify-bash.jsonl`). There is no exit
  code field. A failed call is `is_error: true`: for a non-zero exit the content is `Exit code N` followed by the
  output, and for a hook denial it is the hook's error text. In both cases the event's `tool_use_result` is the string
  `Error: ` followed by that whole content, so it equals `Error: Exit code N` only when the command printed nothing. A
  Bash success has `is_error: false` and `tool_use_result: {stdout, stderr, interrupted, isImage, noOutputExpected}`.
  The `StructuredOutput` call's `tool_use_result` is the string `Structured output provided successfully`.
- Stream, final `result`: `subtype: "success"`, `is_error: false`, `structured_output: {"output": {...}}` (also
  serialised in `result`), `num_turns`, `total_cost_usd`, `usage`, `modelUsage`, `permission_denials`,
  `terminal_reason: "completed"`, `session_id`. The structured output arrives as a `StructuredOutput` tool call; the
  CLI injects a `[structured-output-enforce]` user turn when the model first answers in text.
- Stream, turn ceiling: `result` with `subtype: "error_max_turns"`, `is_error: true`, `terminal_reason: "max_turns"`,
  no `structured_output` key, no `result` field, `errors: ["Reached maximum number of turns (2)"]`; exit 1.
- Stream, `rate_limit_event` also appears on a healthy OAuth session with `status: "allowed"` (one per run here);
  only `status: "rejected"` is a usage limit.
- Resume: see "Resuming a guarded build session under a Lattice-chosen id" below.
- u4, partial: while exhausted, `account/rateLimits/read` returns `ordinaryUsageAllowed: false`,
  `rateLimits.rateLimitReachedType: "rate_limit_reached"`, `primary.usedPercent: 100` with `resetsAt` (epoch
  seconds) and `windowDurationMins: 10080`, `secondary: null`, and the same bucket under `rateLimitsByLimitId.codex`;
  `decode_quota` holds on it. Whether idle quota needs this probe is not determined: that needs a non-exhausted
  account to compare against a model turn.
- u4, partial: the exhausted `codex exec --json` stream is `thread.started`, `turn.started`, `error` (`message`:
  the usage-limit text with the reset time), `turn.failed` (`error.message`, the same text); no `turn.completed`, no
  usage; exit 1.
- `gh pr checks --json` exits 0 even when a check failed (state `FAILURE`, bucket `fail`).

## Resuming a guarded build session under a Lattice-chosen id (claude 2.1.323, 2026-11-21)

Through `SessionRunner.launch` / `run` for a guarded build session (access `write`, tools `Bash,Edit,Read,Write`,
production stream parser, `--restricted`, the Lattice-only Claude login); only the persistence flag
(`--no-session-persistence`) was replaced. Each step ran in a fresh clone of the root's local-folder origin.

- O1: `--session-id U` (U = `uuid5(<fixed namespace>, "<issue id>/<claim id>")`) was honoured; init and result report `U`.
- O2: `--resume U --system-prompt-snapshot off` in a second clone: exit 0, init and result report `U`, and the session
  repeated a code held only by the first conversation. `pwd` was the new clone; file-tool and Bash writes there landed.
  Writes to the first clone were refused (file tool; Bash "Operation not permitted"), as were reads of the denied
  `<root>/state/` path (file tool "denied by your permission settings"; Bash "Operation not permitted").
  `pkill -f <pattern>` was rejected by the guard hook (`tool_result_meta` decision `reject`, source `hook`; parser rule
  `kill-by-pattern`).
- O3: a second resume, a `--model` change (sonnet to opus; init reports the new model, which the parser checks) and an
  `--effort` change (low to medium) were each accepted, id kept.
- O4: `--resume <never-used uuid>`: no init event, one `result` with subtype `error_during_execution` (`is_error` true,
  0 turns), stderr `No conversation found with session ID: <id>`, exit 1; the production parser raises
  `OracleProtocolError`. Behind the wrapper that exit code was not captured (the process group is torn down first);
  the same argv replayed directly exited 1.
- Transcripts stay in the Lattice-only Claude folder (`claudeConfigDir`); Lattice deletes none of them.

## What a confined `codex exec` session does (codex 0.171.0, 2026-11-21)

Through `SessionRunner` / `ReadOnlySession` with a Codex route on a throwaway root and a small local git repository.

- P0, usage without a model session: `codex app-server` over stdio, `initialize` then `account/rateLimits/read`, exit 0
  in 0.5 s; the reply decoded with `decode_quota` from `lattice/worker/codex_quota.py` as it stood at `07db998c`
  (main deleted that module in `7e7cfd77`; it needs `expected_account`, which the spike took from the reply itself,
  so account binding was not exercised). Claude: a control request `get_usage {skip_behaviors:true}` on a `--tools ""` stream-json
  session, exit 0 in 0.8 s; reply keys `behaviors`, `rate_limits`, `rate_limits_available`, `session`,
  `subscription_type`; the `initialize` reply's `account.tokenSource` is `CLAUDE_CODE_OAUTH_TOKEN` for a `claude setup-token` login and `none` for no login, while `get_usage` reads alike for both (claude 2.1.323); `rate_limits` windows hold `utilization` and `resets_at` (`seven_day` set, `five_hour` null).
  No decoder for either reply exists on main.
- P1: with `--skip-git-repo-check`, a read grant on the folder `/usr/bin/xcode-select -p` prints, and
  `-c shell_environment_policy.set={GIT_CONFIG_GLOBAL="/dev/null",GIT_CONFIG_NOSYSTEM="1"}`, `git rev-parse HEAD` and
  `git log -1` ran as `command_execution` items with exit 0 and the right commit (two `xcrun_db` stderr lines).
- P2: the clone was unchanged on disk after each run that was checked (the three write attempts and the four P6 runs). `git commit --allow-empty` and `touch probe` do not appear as
  `command_execution` items in three sessions; the model alone reported exit 128 and "Operation not permitted". A failed
  command does appear with status `failed` (P6), so the missing items are unexplained and the refusal is unproven from
  the stream.
- P3/P4, production schemas through `--output-schema`: scope (both kinds) and audit are rejected before any model output
  (2 to 3 s): every property must be in `required`. Plan is rejected: the root must be an object (top-level `oneOf`).
  Critic, PM and decide pass unchanged.
- Account apps: with `--ignore-user-config` a session could still list the account's connected apps through
  `list_mcp_resources`; `--disable apps` (accepted by `--strict-config`) empties the list. The launch at `a9fdc105` does
  not pass `--disable apps`.
- P5, rules for the strict structured-output API: every object lists all properties in `required` and keeps
  `additionalProperties: false`; an optional property becomes `anyOf [original, null]`; `oneOf` becomes `anyOf`; `const`
  becomes a one-value `enum`; an array needs `items`; a non-object root is wrapped as `{result: ...}`; `$schema` and
  `title` dropped; `minItems`, `maxItems`, `minLength`, `pattern`, `minimum`, `enum` accepted. With only the schema
  adapted no repo-reading role ran a command: the role prompts name Read, Grep and Glob, which Codex does not offer.
- P6: the production prompt plus one appended paragraph, the strict schema and `--disable apps`:

  > In this session the Read, Grep, Glob and StructuredOutput tools do not exist. Read the repository with read-only
  > shell commands instead (for example ls, cat, rg, git log, git show); that is allowed and expected. Change nothing.
  > Your final message is the result and must match the response schema.

  Scope (not mixed; 4 reads), critic (2) and audit (2, one `failed`) read the repo and the stage parsers accepted the
  results. Plan read the repo (2) and returned needs-input for an open ask (`PlanRefused`); no accepted plan shown. No
  `mcp_tool_call`, no `file_change`; clones unchanged.
- Not tested: scope with the mixed kind under P6, a plan on a clear ask, the audit's later file check, web search,
  builds.
