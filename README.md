# Lattice

Lattice is a software engineering team in a box for the owner's repos, a Python and React project that runs on the
owner's Mac. A question or an ask goes in; a cited answer, or a change built and verified on a branch in the owner's folder, comes out.
Lattice opens a folder on the Mac, as Codex or Claude Code do. The controller writes to GitHub only when the owner presses Publish.
A worker written in plain code moves each issue through its stages, starts a native CLI session for each phase
that needs a model, checks what the session reports against the real artifact, and keeps the state in SQLite.
[The vision](docs/vision.md) says where Lattice is going and what is built.

## Run it

Use a **trusted folder** and one installed, signed-in CLI. Claude Code, Codex and Antigravity run as you,
with their usual login, settings, tools and permissions. Lattice asks readers to leave files alone and checks
the resulting work. It adds no sandbox or permission bypass. A session can reach whatever your CLI can.

From the Lattice checkout with uv, Python 3.15.2 and Git installed, point `folder` at your project.
With the wheel installed, use its Python instead of `.venv/bin/python`.

```bash
uv sync --locked --python 3.15.2
ROOT="$HOME/.lattice"
folder="$HOME/Projects/my-project"
lattice() { .venv/bin/python -I -m lattice --root "$ROOT" "$@"; }
repo=$(lattice init --folder "$folder" --provider codex)
issue=$(lattice question --repo "$repo" "Where should I start reading this project?")
lattice worker --until-idle
lattice show "$issue"
```

Choose `claude`, `codex` or `antigravity` (the `agy` executable), or omit `--provider` if only one is on PATH.
`init --folder` creates a private root and prints the profile name. Run `lattice list` in another shell
with the same setup to see open work. Leave off `--until-idle` for a continuous worker.

Questions use a snapshot of a plain folder. For changes, use a local Git repository with a commit and
a Git identity, then run `lattice change --repo "$repo" "Describe the change"`. Lattice works in a copy
and delivers the verified result on its own branch, leaving your checked-out files alone.
No GitHub login, remote, second user or UI build is required. [The operator guide](docs/python-mvp.md)
covers planning tools, provider settings, progress, recovery and optional integrations.

## Local browser

Build the optional UI with `pnpm install` and `pnpm build`. Start the API in the checkout with the same
`ROOT` as the worker.

```bash
.venv/bin/python -I -m lattice.api --issue-db "$ROOT/db/lattice.sqlite" \
  --repos-dir "$ROOT/repos" --host-config "$ROOT/host.json" \
  --ui-dir "$PWD/out" --local-launch "$ROOT/open.html" --port 8765
```

Open `"$ROOT/open.html"` in your browser (on a Mac, `open "$ROOT/open.html"`). Keep that file private.
Each use replaces the current owner session. Reopen the file after restarting the API.
This mode binds to loopback and is for this Mac only. Keep the worker running to process submissions.

## Remote API and GitHub sign-in

For remote access, use the explicit OAuth setup below. Never expose the local launch file through a web server.

With the Lattice wheel installed, use distinct, existing owner-private databases in trusted local
directories. Provision the auth database with `python -m lattice.auth bootstrap-owner --db PATH
--github-id ID` in a private directory. Bootstrap creates a LAUT v2 auth database. Startup refuses the old
LAUT v1 format: keep the v1 file and bootstrap v2 at a new path, then point `--auth-db` there. Use a disposable
copy of a Lattice database as the issue database, first brought to the current schema with
`python -m lattice.state PATH`; a database from the TypeScript era (version 18) upgrades the same way.
Set both database files and your operator-provided OAuth secret file to mode `0600`. The secret file
contains one token on its own line.

```bash
python -m lattice.api \
  --auth-db "$HOME/.lattice/sandbox/auth.sqlite" \
  --issue-db "$HOME/.lattice/sandbox/issues.sqlite" \
  --public-origin https://lattice.example.com \
  --github-client-id YOUR_PUBLIC_CLIENT_ID \
  --github-client-secret-file "$HOME/.lattice/sandbox/github-oauth-secret" \
  --port 8765
```

The OAuth callback is `https://lattice.example.com/auth/github/callback`. The dedicated HTTPS
ingress forwards the exact public `Host` and raw request URL to `127.0.0.1:8765` and omits
query strings, request bodies, cookies and authorization headers from its logs. Include any non-default
HTTPS port in the origin and forwarded `Host`. Pass `--repos-dir` an absolute directory of repository profiles,
the same `<name>.json` files as a root's `repos/`. A profile with a `project` key such as `"DEMO"` maps that
project to the profile's repo, and each project key may appear once. Unmapped projects use `lattice`.

Browser sign-in starts at `GET /auth/login` and returns to `/`.
The enabled owner can create projects and admitted members can read the list.
`GET /auth/session` provides the current account as JSON.

A native iOS client exists separately and is not part of this repo.

Native sign-in opens `GET /auth/native/login` in the system browser with `code_challenge` (S256)
and independent `state`, both 43-character unpadded base64url values. After GitHub sign-in the
server returns to the app return URL set as `nativeReturnUrl` in host.json (read from `--host-config`; unset, native sign-in is refused) with `grant` and `state`. Validate
the returned state, then send `grant` and `code_verifier` as JSON to `POST /auth/native/exchange`
within two minutes. The response provides `credential`, `id` and `role`. Send the credential as
`Authorization: Bearer <credential>` over HTTPS to `GET /auth/native/session`,
`POST /auth/native/logout`, or `GET /api/projects`. On the project list, a supplied
`__Host-lattice-session` cookie selects browser authentication. All other project routes
require a browser session.

## The UI

**New ask** (`/`, and `/projects/<KEY>` for one project) is one composer with a project chip and pictures. Modes are optional: with no mode an ask runs the normal pipeline with no playbook. Lattice may pick a mode for an ask, or type `/` at the start of the text to force one: Debug (`debug`), Refactor (`refactor`), Tests (`tests`), Answer (`answer`) or Audit (`audit`, a cited read-only review). Arrow keys move, Enter, Tab or a click picks, and Escape closes; the pick shows as a removable pill and is sent as the issue's `executionSettings.skill`. An unmatched `/word` stays text. The ask page names the mode only when there is one, and whether you chose it or Lattice picked it. The sidebar has a project
switcher and lists asks as Needs you, Running and Done, and opens Settings as a sheet.

**Send** saves the ask and its pictures in this browser until Lattice confirms delivery. If you lose the reply, open New ask
in the same browser and choose **Retry send**. It uses the original folder and pictures and leaves newer drafts alone.
Sending a fresh ask with the same words creates a separate issue. **Discard** removes the local copy only.
It leaves any issue already received by Lattice intact.

`POST /api/issues` accepts an optional owner-scoped `submissionId` (1–64 ASCII letters, digits, dashes or underscores).
Replaying the same submission returns the issue, changing its content gives 409, and a deleted issue gives 404.
A browser owner can include `pictures` (ordered attachment bodies) by sending the stable `ownerId` from `/auth/session` in
`X-Lattice-Submission-Owner` with a keyed request. Only this path adds room for eight base64 pictures to the 4 MiB body limit.

Every ask has one page (`/issues/<ref>`), read as one conversation in time order: the owner's words, messages with the team's replies, a few
lines for what the checklist does not show, one checklist card that ticks itself off (the plan's first line, then a row per part or stage), and the
result: a TL;DR of what the team says it did, then the proof from the records (each Done-when item with the result its check recorded, and the branch
or pull request), or a line saying that no current item-by-item check result is on record. A question with its answer buttons comes last, below the card, and folds to one line once answered; a done ask folds all of that to one line.
What the team is doing now, and the message box, stay pinned under it (a member sees the conversation but no message box or action buttons), and the
work panel beside it, closed at first, holds the Map, Plan and Evidence. A checklist row opens the part or run it is about in a pane. A part opens the same page for itself, and an agent
(`?run=<claim>`) shows what it said it did, then its transcript with tool calls folded. The transcript shows what the agent said and
the names of the tools it used, never a tool's input or output. Only the owner can read it (`GET /api/issues/<ref>/runs/<claim>/transcript`);
GitHub token shapes are hidden when it is stored, but any other secret an agent quotes in its own words is kept as said, a known
residual risk. A question ask shows its answer with its sources. The "..." menu edits the words, adds a picture or
cancels the ask.

To act on a completed answer or audit, send a message such as “Fix the findings in severity order.” The team checks
that the message asks for implementation, then links a new reviewed plan and its progress in the original conversation.
The answer, citations and pictures travel with it. Questions stay in chat. Use the question controls for owner decisions
and **Publish** for changes that need to reach the project's base branch.

The UI fetches relative `/api/*` paths, which only the Python API serves. `pnpm build` exports it to `out/`, and
`python -m lattice.api ... --ui-dir "$PWD/out"` serves it with the API and the chosen sign-in on one origin. a page
request without a session is redirected to sign-in, and a 401 from `/api/*` sends the UI there too (see
`docs/python-mvp.md`). `pnpm dev`
(http://localhost:3000) shows the UI without data.

## Develop

```bash
pnpm install
pnpm check                    # eslint, tsc, next build
bash tests/reference/run.sh   # ruff, import-linter, then every proof in tests/reference
```

CI runs both halves. `run.sh` needs uv and Python 3.15.2.

To look at the UI on seeded data, run `pnpm build`, then:

```bash
PYTHONPATH=tests/reference uv run --locked --no-python-downloads --python 3.15.2 python tests/reference/support/ui_preview.py
```

It starts the API on a temporary database, seeds three projects with asks in every state, prints each fixture and a
loopback URL that is already signed in, and cleans up on Ctrl-C. Use `--scenario empty` for one empty project,
`--no-session` to see it signed out (pages redirect to `/auth/login`, which the preview answers with a local
notice instead of GitHub sign-in), `--fail '<METHOD> <path regex>'` to make matching calls answer 503, and
`--refuse-answers <code>` or `--delay-answers <seconds>` to test how the answer form handles a refusal or a slow reply.
`--host-config <absolute host.json>` gives Settings > Connections real provider settings; the API then keeps your
real HOME, where the provider CLIs keep their sign-ins.
The forwarder answers 403 to any other `Host`, and to a write without the printed origin, so `curl` writes need
`-H 'Origin: <the printed URL without its trailing slash>'`.

The domain rules are in Python. Readiness and cycle detection live in `WorkGraph` (`lattice/domain/graph.py`). Writes
go through `write()` (`lattice/state/workflow.py`), one SQLite transaction that applies the change, expires stale
leases, reconciles readiness (revoking claims that became blocked), and appends outbox events.
Readiness is recomputed over the whole graph on each write. That is simple and consistent, and it is sized for
thousands of issues rather than millions. The queue offers only actionable work: `todo` issues whose blockers are
resolved, including blockers inherited from ancestors, and whose sub-issues are all resolved. A worker claims a job
with a lease, heartbeats while it works, then completes or releases it. Completing a job unblocks its dependents.
