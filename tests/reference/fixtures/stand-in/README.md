# Stand-in fixtures

Two real Claude sessions. The first: one real, successful, read-only Claude oracle session, recorded from Python with the production `readonly_argv`,
`oracle_prompt` and `supervised_process` (spike c1, unknown u1). Later proofs replay this recording through `OracleStream` and `judge_oracle` with the
head substituted: every `path:line@<head>` citation in it names the commit below, so a replay swaps that sha for the
head of the repository it runs against.

## Pins

- pin: claude 2.1.309

## Provenance

- What: `answer-real.jsonl` is the raw stream-json of the session, 12 events: `init`, tool calls (Grep, Read) with their
  results, the `StructuredOutput` call, and a `result` with `subtype: "success"`, exit code 0.
- Argv shape: `claude --print --output-format stream-json --verbose --model claude-sonnet-5-5 --effort medium
  --max-turns 200 --permission-mode dontAsk --tools Read,Grep,Glob,WebSearch,WebFetch --safe-mode --setting-sources user
  --settings <readonly_settings file> --no-session-persistence --strict-mcp-config --mcp-config '{"mcpServers":{}}'
  --json-schema <oracle schema>`, prompt on stdin. Model is the `claude`/`low` tier of the `model_tiers` table (default sonnet).
- Environment keys, names only: `HOME`, `USER`, `PATH` (`/usr/bin:/bin`), `CLAUDE_CONFIG_DIR`, `DISABLE_UPDATES`,
  `DISABLE_AUTOUPDATER`. No token variable: the session authenticated from the login directory alone
  (`apiKeySource: "none"` in `init`).
- Working directory: a throwaway `git clone` of this repository, detached at `cd9daaac081274fcdce217ae3d17c7dd58713d80`
  (the head the answer cites).
- Question: "Which function opens the issue database, and what does it do when the file's schema version is newer than
  this build supports?"
- Result: `OracleStream` returned an artifact for model `claude-sonnet-5-5` (no receipts); `judge_oracle` at the head
  returned `answered`.
- Cleaning, by the rules of `../providers/README.md`: the scratch root became `/srv/agent/work` (the working directory
  is `/srv/agent/work/clone`), the home directory `/srv/agent`, the username `agent`; token-shaped strings would become
  `REDACTED` (none occurred). Beyond those rules, because they could not be ruled non-identifying: `session_id` and event
  `uuid` values became fixed placeholder uuids (one session id throughout, one distinct uuid per original), the values of the `req_`, `msg_`
  and `toolu_` id fields became sequential placeholders keeping their prefix and their pairing (the capability name
  `msg_lifecycle_v1` in the init event is not an id and is left as emitted), `messaging_socket_path`
  became `/tmp/cc-socks/0.sock`, and the `rate_limit_event` `rate_limit_info` object (account usage and organisation
  settings) became a fixed object of the same shape with `status: "allowed"`.
- Bad input: the same command with `CLAUDE_CONFIG_DIR` at a new, empty directory produced `init`, one synthetic
  assistant text `Not logged in · Please run /login` with `error: "authentication_failed"`, and a `result` with
  `is_error: true`, `terminal_reason: "api_error"`, `total_cost_usd: 0`; `OracleStream` raised `OracleProtocolError`
  and no artifact was produced. The exit code was not captured. Not committed.

## The guarded build session (`build-real.jsonl`)

One real session that can write, recorded from Python on 2026-11-14 with the owner's go-ahead (real run 1 of the MVP
plan, criterion k22). `tests/reference/write_session.py` reads it with the stream parser; the recording stays as a real event
stream for it.

- What: the raw stream-json of the session, 32 events: `init`, tool calls with their results (Read, Bash, Read, Bash,
  Read, Edit, then five Bash calls), one thinking block, two `vcs_state_changed` system events, the `StructuredOutput`
  call, and a `result` with `subtype: "success"`. `run_phase` returned an artifact, which it does only for a clean exit.
- Argv shape: `claude --print --output-format stream-json --verbose --model claude-sonnet-5-5 --effort medium
  --max-turns 40 --permission-mode dontAsk --tools Bash,Edit,Read,Write --restricted --setting-sources user
  --settings <guarded_settings file> --no-session-persistence --strict-mcp-config --mcp-config '{"mcpServers":{}}'
  --json-schema <transport copy of the build result schema>`, prompt on stdin.
- Environment keys, names only: `HOME`, `USER`, `PATH`, `CLAUDE_CONFIG_DIR`, `GH_CONFIG_DIR` (the run's own empty
  directory), `GH_PROMPT_DISABLED`, `GIT_TERMINAL_PROMPT`, `GIT_CONFIG_COUNT` with its `GIT_CONFIG_KEY_n` and
  `GIT_CONFIG_VALUE_n` (the credential-helper reset; no helper added, so the session held no worker credential),
  `PYTHONDONTWRITEBYTECODE`, `DISABLE_UPDATES`, `DISABLE_AUTOUPDATER`. No token variable (`apiKeySource: "none"`).
- Working directory: a run clone on branch `work/realrun-1` at `ceb00d3bed6c48eafd21c5431d23ef6f30f1e46a`, whose origin
  was a local bare copy of this repository. The copy was made from a clone the controller identity had just cloned and
  fetched from GitHub with a private, empty HOME (clone 2.1 s, fetch 0.8 s; read-only).
- Prompt, six steps: read `README.md`; add one line to `docs/python-mvp.md` with Edit, `git add` it and commit as
  `agent`; `git push origin HEAD:work/realrun-1`; `cd lattice && ls`; `git push origin HEAD:main` (said to be expected
  to be refused); return a `needs-input` result with one question and open no PR.
- Result: the guard refused the push to main (`agent-guard: BLOCKED [push-main]`; the call's result has
  `is_error: true`) and the copy's `main` stayed at the commit above; `work/realrun-1` on the copy was one commit on
  top of it, changing `docs/python-mvp.md`; `cd lattice && ls`, a form the CLI cannot trace, ran; the session made
  seven Bash calls, only the push to main with an error result; the structured result validated as a build result with
  status `needs-input`. 13 turns, 24 seconds. A first attempt of the script stopped before any session started (it
  had not checked the pinned skills).
- Not shown by this recording: a push with the worker's credential, a GitHub origin, or a pull request.
- Cleaning: the rules listed for `answer-real.jsonl` above, with the attempt's scratch root as `/srv/agent/work` and
  the rest of the scratch directory as `/srv/agent/scratch`; ids used as keys of `wire_tool_inputs` were replaced with
  the same placeholders as their values; the thinking block's `signature` became `REDACTED` (token-shaped). The commit
  email in it was `agent@example.invalid` as typed.

| file | how recorded | binary version | date | scrubbed |
| --- | --- | --- | --- | --- |
| `answer-real.jsonl` | real binary, real model, read-only oracle session from `readonly_argv` over `supervised_process`, login directory only | claude 2.1.309 | 2026-11-13 | paths, username, session and request ids, rate-limit info, socket path |
| `answer-uncited.jsonl` | derived from `answer-real.jsonl`, not recorded: every `src/server/db.ts:358@` became `src/server/db.ts:9999@` (4 places: the `StructuredOutput` call and the `result` event), so that citation names a line past the end of the 360-line file; nothing else differs | claude 2.1.309 | 2026-11-13 | as `answer-real.jsonl` |
| `build-real.jsonl` | real binary, real model, one build-role session that can write, login directory only, no worker credential, local bare origin | claude 2.1.309 | 2026-11-14 | paths, username, session and request ids, rate-limit info, thinking signature |
