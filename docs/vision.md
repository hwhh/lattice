# Lattice: Vision and Operating Model

## Status

This is the one statement of what Lattice is and how it works, and it is the current vision. On 2026-11-15, in the cleanup, the owner made it supersede four Linear documents: North Star, North Star: design rules, Vision baseline (2026-10-27) and Course correction (2026-11-05). Those documents are superseded, and the 2026-11-15 cleanup deletes them from Linear.

Stage agents run with no MCP and cannot read Linear. They can only read files, and they get the repo's `AGENTS.md` plus a small skills library (see Packaging), not this whole document.

Where this document and the history disagree, this document wins. The history keeps the evidence and the reasons.

Settled on 2026-11-15, after the first draft:

- The TypeScript system (the dispatcher and the Next.js server) is being deleted now, not kept as legacy (owner decision). The React UI stays and moves onto the Python API.
- The owner's planning decisions are recorded under [Owner decisions](#owner-decisions).

## One chat owns the workflow

The PM follows one ask across its plan, builders, verification and publication. A small change can ship alone. A larger ask can yield multiple PRs in one repository. Each builder can resume its part after interruption. The dispatcher owns progress and stores the evidence between sessions.

## What Lattice is

Lattice is a software engineering team you can deploy into any repo. You type an ask in plain English. It works out what you mean, researches, splits the work into small pieces, builds them in parallel, checks its own output adversarially, leaves the change on a branch in your folder, and tells you when it is done. It writes to GitHub only when you press Publish. It interrupts you only for a real decision.

The owner, 2026-11-05: "a Codex/Claude replacement I can deploy in any repo, ask it questions, and it executes like a SWE team would, instead of me prompting a single chat thread."

Three tests define it:

1. **It executes; you don't steer.** An ask goes in and verified work comes out as a branch in your folder. No long chat nudging each step.
2. **It answers as well as builds.** "How does X work?" and "Is Y safe?" are valid asks. They close with a cited answer and no PR.
3. **It goes anywhere.** A repo is a parameter: open its folder, with no change to Lattice. Publish needs only the one-page CI contract.

The point of all of it: the owner stops being the message bus between chat sessions.

## How it works

Plain code runs the system; agents only do the work. Lattice is the queue and holds all state. The dispatcher is a deterministic loop with no LLM: each tick it reads state, decides, acts and records.

**How an ask moves.** Every ask ends as a verified branch in the folder with proof, or answered with citations. Publish, pressed by the owner, merges it. The dispatcher (plain code) moves every step. Fresh agents do Scope, Answer, Plan, Build, Verify and the audit.

| Step | What it does | Next |
| --- | --- | --- |
| Ask | Plain English | Scope |
| Scope | Routes the ask | Answer (a question); Build (small: one leaf); Plan (anything bigger) |
| Answer | Cited, no PR | — |
| Plan | Planner + critic | Build |
| Build | Leaves in parallel | Verify; back to Plan with a blocker |
| Verify | Real entry point | Merge; back to Build for rework |
| Merge | Puts the verified head on the ask's branch in the folder | Combine |
| Combine | Parent on main | Done |
| Done | Proof recorded | The milestone audit, once the milestone's gates pass |
| Milestone audit | Black box, quality, course | The orchestrator, with its findings |
| Orchestrator | Answers findings, sets the next milestone | — |

Scope routes each ask: a question to Answer, a one-leaf change straight to Build, anything bigger to Plan. There are two back-edges: a verifier rejection goes back to its builder, and a blocker becomes a new leaf that the original waits on.

- **Agents are disposable.** Each gets one job, the brief and the repo, then ends. Every agent starts through one executor-agnostic service (`AgentService`), which routes across Claude, Codex and Google Antigravity by role, difficulty, cross-family diversity and live remaining quota. Planning and critique use frontier models, and the critic and verifier prefer a different model family from the planner or builder. A builder is resumed for rework until its issue is done, because it already holds the context.
- **Outputs are claims.** The dispatcher checks every claim against the artifact: the branch holds the verified head, the verifier's verdict is bound to that head, and the folder moves only on the ask's own branch. Nothing merges by itself: Publish pushes, opens the pull request, waits for its checks and merges at the head it checked, only after the owner's press.
- **Risk is approved, not refused.** Risky work (a migration, a gate change) runs normally. The owner's Publish press approves the verified head; a fix Publish makes to CI files stops until the next press. The exception is an ask that would break a rule written in the repository's AGENTS.md: it waits at scope with one question for the owner, and proceeds only on the owner's answer.
- **Self-healing is crash-only.** A part that dies, hangs or fails is killed, its worktree deleted, its claim released, and the work retried, then parked with the raw error. A park clears itself when its cause clears. There are no per-failure handlers.
- **Leases and fencing.** One claim per issue; a stale worker's write is refused. Publish merges only at the head it checked; it merges main in first when there is a conflict or the repo requires the branch to be up to date.

## Building blocks: the work graph

Every ask becomes a dependency graph of small blocks. Blocks that don't depend on each other are built in parallel; the rest are built in order, foundations first. Each block is proven on its own, and again when it is combined with the others.

**Example: like a house.** Foundations first, independent parts in parallel, then combine. An example ask, for the milestone "teams can pay for seats", split into a dependency graph:

| Wave | Block | Needs |
| --- | --- | --- |
| 1 | Data model: the foundation | — |
| 2, in parallel | Billing API | Data model |
| 2, in parallel | Invoice job | Data model |
| 3 | Billing page | Billing API |
| Combine | Team billing: checked as a whole | Billing page, Invoice job |

The first four rows are one block each: one PR, built, tested and verified on its own. The parent is verified again on main once its blocks are combined. The finished subgraph is the milestone.

**Breaking down.** The planner assesses the size and scope of the ask and splits it into up to seven PR-sized blocks per plan (or whatever per-project / per-ask `executionSettings` cap the owner configures). Any `XL` part too big for one PR sets `split: true` and is planned recursively (`depth` up to 3) until every leaf is a block: one job, one PR, a Done-when, a bad input, and the blocks it needs. Wave-based timeline estimates (`estimate_days`, `start_date`, `due_date`) are projected from the dependency DAG onto parent and child issues. The critic rejects a graph whose blocks are too big to verify alone, or whose edges are wrong.

**Nothing asked is lost in silence.** A plan accounts for the ask in its own words (`request`): each thing asked, quoted, with the criteria that prove it; what is left out, and why; and what asks for nothing. Code takes out an entry whose words are not the owner's, and tells the critic every sentence left without one, so the account by itself never stops a plan; the critic judges those sentences, and whether a criterion is as strong as the words. The owner hears what is left out as the plan is made. Each block carries the words it serves, a split block's plan accounts for those, and the ask's last check looks for what is missing against the ask itself.

**Running the graph.** An edge means "needs". The graph has no cycles. The dispatcher starts every block whose needs are all done, so independent blocks run side by side and dependent ones wait. Nothing waits as a live process: waiting is an edge in Lattice.

**Combining.** When a parent's last child merges, the parent is verified on main as a whole. This repeats up the tree, so every level is proven twice: alone, then together.

**Incremental progress.** Each merged block leaves main working, and each wave builds on proven blocks. A subgraph that delivers an outcome a person can see is a milestone, and it is audited before the next one starts.

**Changing the graph.** A builder that finds a missing foundation doesn't build it in passing. It reports a blocker; the planner adds a new block and an edge, and the original waits on it. A blocker that would break a written rule is refused, and the builder is told why and carries on without it. A block whose build cannot finish (it hits its turn limit twice, or keeps being sent back with no progress) is planned again, once, into blocks that must still deliver what it was to: smaller ones when it was too large, another approach when it was not; its siblings go on, and it is verified when its new blocks are merged. A block that still cannot finish waits, with its work kept; only what depends on it waits with it, and it is tried once more after other blocks of the ask have landed.

The same rule applies to Lattice itself and to everything Lattice builds: small, well-engineered blocks put together like building blocks, never one large piece. A block that can't be tested, audited and verified on its own is a planning defect, and it is split.

## Shared context, the shepherd and the autopilot

Agents never talk to each other directly, but they don't work blind either. They share a context store, they can ask a shepherd agent, and they run inside a feedback loop that keeps the whole system on course. This replaces the 2026-10-27 rule "no channel between agents", which made every fresh agent work out again what others already knew.

**Who talks to whom.** Agents share context and ask the shepherd; code keeps it on course. Agents never message each other. Every message, decision and change is stored in Lattice.

| From | To | What passes |
| --- | --- | --- |
| Stage agents: plan, critic, build, verify, answer | Shepherd (PM): a fresh agent per call | Ask and answer, both ways |
| Stage agents | Lattice: queue, graph, context store, event ledger, telemetry | Context, both ways |
| Shepherd | Lattice | It reads the snapshot |
| Shepherd | Dispatcher (code): the autopilot, control laws in an envelope | Proposals |
| Dispatcher | Lattice | State, both ways |
| Dispatcher | `decide()`: a choice and a confidence | Judgements, both ways |
| Owner: sets the envelope | Lattice | Answers, limits |

**The context store.** Lattice keeps an append-only notebook for each ask and for each repo. An agent's result can add typed entries: a finding, a decision, an interface, a gotcha ("the tests need Postgres running"). Each entry carries its evidence and the run that wrote it, and the dispatcher checks it like any other claim. The next agent's brief includes the entries that matter for its block: its parent's, its dependencies' and the repo's. Nothing is worked out twice.

**What the parts of one ask share.** Each time a planner or a builder starts, code reads the stored runs of the ask's other parts and tells it, as quoted data within a fixed size, what the owner said on them since, which outranks the rest, what their plans decided and leave out, what went wrong when they were checked and what their builders noticed beside their own work. What was said, decided and left out has a share of its own, so findings never crowd it out. No agent writes or rewrites this, so nothing in it is lost to a summary, and what the owner has since redirected, and what a canceled part said, drops out. A checker is told only what the owner said, without the question, and what the plans leave out, and reads the project’s notes as they stood before the ask it checks. The audit is told what is left out too. A build that was sent back is given its own earlier project notes to return. When the ask is done the PM is told what the builders noticed, so that it can propose it.

**The shepherd.** The workflow PM settles a stage’s blocking questions from stored state. A fresh session reads the ask, progress, current scope and previous decisions. The dispatcher records the answer and resumes the stage. An owner-only choice stays in the same chat.

**The autopilot.** The dispatcher is a control loop. Its sensors are the telemetry it already records: outcomes, reworks, parks, tokens and quota per run. Its controls are parameters: model and difficulty, turn limits, critic rounds, slots and budgets. Control laws in code move them inside an envelope the owner sets. A rework raises the difficulty one rung; quota under its reserve holds LLM work; a stage that keeps queueing gets another slot. As on an aircraft, the control law is deterministic and the pilot sets the limits. Where no law applies, the shepherd may propose a change. The dispatcher applies it only inside the envelope, and logs it so it can be undone.

**Decisions, not edge cases.** Many small judgements are a typed choice, not an essay: is this CI failure a flake, which class is this park, does this ask need a plan? They all go through one `decide()` module: a question, fixed options and the state go in; one option, a confidence and a reason come out. Its backend can be a decision model (OpenAI's Decisions API or TypeSafe's Jev) or a cheap structured call through the router. Code acts only above a confidence threshold; below it, the question goes to the shepherd or the owner. Every decision is logged, so the audit can check it and replay it as a test.

**Guard rails.** Context entries need evidence, have a size cap, and can be superseded. The shepherd's answers are quoted to agents as data, not instructions. Every message, decision and parameter change is in Lattice's log.

## Priorities and principles

When two goals conflict, the higher one wins.

| # | Priority | Means | Measured by |
| --- | --- | --- | --- |
| 1 | Correct and robust | Every stage output is a claim checked against the real artifact. Bugs found by audits come before new features. | Escaped defects; audit findings open; duplicate claims (0) |
| 2 | Self-healing | A failed part is discarded and retried, then parked. Parks clear when their cause clears. The owner hears only when that runs out. | Time from fault to clean state; parks cleared with no human |
| 3 | Autonomous | No human between agents. Questions by push; everything else by policy. | Human touches and blocking questions per finished ask |
| 4 | Fast and efficient | Ceremony in proportion to risk; quota spent on work, not on repeat checks. | Lead time ask to finished branch; quota per finished ask |

Principles that apply to every change, in Lattice and in any repo Lattice works on:

- **KISS.** When two designs meet the criteria, take the one with less mechanism.
- **Small, isolated modules.** Each module has one job, a narrow interface and no knowledge of the others' insides. Systems are assembled from these blocks, never built as one large piece. Think of each as a micro-service in shape: replaceable on its own and testable on its own. They run in one process unless a measured need says otherwise; a network boundary adds failure modes and is not the default.
- **No premature optimisation.** Build the simplest thing that is correct. Add capacity, caching, parallelism or a second agent only when a measurement shows the need. Speed is the last priority, not the first.
- **One general mechanism per concern.** No code branch per edge case. Handle the general case and refuse the rest at the boundary with a clear error.
- **Reuse before building.** Use an existing tool, library or pattern before writing a new one.
- **Context is a budget.** Agents get only what their one job needs. Summaries move up; raw material stays down (see Roles).
- **Visible.** Every run leaves a record a person can read at a glance.

## Roles

There are seven fixed roles. One is code; six are agents. Each agent gets a brief for one job, does it and ends. Agents never talk to each other directly: they share context through Lattice and talk to the shepherd (see Shared context, the shepherd and the autopilot). The orchestrator role below is the shepherd.

| Role | Kind | Job | Reads | Never reads |
| --- | --- | --- | --- | --- |
| Dispatcher | Code, no LLM | Moves each issue through the stages; checks every agent claim against the real artifact; retries, parks, requeues | Lattice state, git, CI status | — |
| Orchestrator | Agent, fresh per event (the PM) | Turns asks and milestones into issues; picks the next milestone; answers audit findings (accept, rebut with evidence, or replan) | Summaries only: issue status, verdicts, gate results, proof records, audit reports | Diffs, code, logs, transcripts |
| Planner | Agent, fresh | Researches the repo and the web; splits the ask, recursively, into a dependency graph of PR-sized blocks, each with a Done-when, a bad input and the blocks it needs; or routes it to answer | The ask, the repo, the web | Other issues' work |
| Critic | Agent, fresh, other model family | Tries to break the plan and its graph (blocks too big, edges wrong); defaults to reject | The plan, the repo | — |
| Builder | Agent, resumable until its issue is done | Builds one leaf in its own worktree and hands back its commits as a branch | Its leaf, the repo | Other leaves |
| Verifier | Agent, fresh, never wrote the code | Runs the change through the real entry point, with one bad input; judges scope and the Code Rules | The leaf, the PR head | The builder's reasoning |
| Auditor | Agent, fresh per audit | Audits a milestone: black-box tests the product, judges engineering quality, takes stock against the goal (see Milestones) | The running system, the repo at main, the gate results | Agent transcripts |

**The orchestrator is a function, not a process.** LLMs are bad at long tasks, so no agent runs for long. The long-running part is the dispatcher: plain code working through the queue and the graph. Code decides when the orchestrator (the PM) runs: when a milestone's gates pass, when an age check finds a stall, and once a day. Each run is a fresh agent given a status snapshot that code builds. It returns structured proposals (file an ask, reorder, split a stuck block, ask the owner), which the dispatcher checks against policy and applies. Its memory is Lattice, not its context.

**The context rule.** The PM never opens a diff, a file of code, a log or a transcript. When it needs to know something, a fresh agent reads the raw material and returns a short summary with evidence links. If the PM finds itself reading code, the summary it was given is the defect to fix.

The same rule holds at every level: a role passes up a verdict and its evidence links, never the raw material.

## Milestones and audits

Work is grouped into milestones, and every milestone ends with an audit. A milestone is one outcome a person can see working, with one or two gates that prove it. It is not a date and not a batch of PRs. In the work graph it is a subgraph: the blocks that together deliver that outcome, built foundations first. The same cycle runs whether Lattice is building itself or working in another repo.

The cycle:

1. **Define.** The orchestrator names the milestone, its outcome and its gates. The gates fail before the work starts.
2. **Build.** The milestone's asks run through the stages.
3. **Audit.** When its gates pass on main, a fresh auditor audits the milestone.
4. **Answer.** The orchestrator answers every finding: accept, rebut with evidence, or replan. Accepted correctness findings are fixed before the next milestone starts.
5. **Next.** The orchestrator defines the next milestone from the goal, the audit and the red gates.

The audit has three parts. The auditor reads no agent transcripts and takes no one's word for anything.

| Part | Question | How |
| --- | --- | --- |
| Black box | Does it work for a user? | Uses the product only through its real entry points, as a user would: real asks, plus bad inputs. Does not read the code to decide whether it works. |
| Engineering quality | Is the code still good? | Reads the repo at main against the Code Rules: large files and functions, nested branches, per-case handlers, tests that earn no place, dead code. Judges the whole codebase, not just one diff. |
| Course | Are we still heading for the goal? | Compares the gates, the metrics and the last milestone's changes with the goal. Asks what a sceptical owner would cancel today. |

The auditor never edits code. Its output is a verdict and a list of findings, each with evidence. It files them through the dispatcher. A class of finding seen twice becomes a gate, a test or a lint, so the next audit doesn't have to find it again.

## Gates and proof

Something is done when a check on the running system says so, not when its PRs merge.

- **A leaf is done** when its proof record exists: "built X; this run through the real entry point shows Y, including bad input Z; it serves gate G." No proof record, not done. A parent is done only when every child is done and the combined whole passes its own check on main.
- **A milestone is done** when its gates pass on main and its audit findings are answered.
- **A gate** is one command that returns pass, fail or *no evidence*, with a value and an evidence link. It runs on main and the real system, fails before the work, and includes a bad input. *No evidence* is never a pass.
- **Gates belong to the owner.** Agents may propose a gate or a threshold; only the owner approves it. Gate files sit where the agent being measured cannot edit them.
- **A goal no gate can measure** (taste, plan quality) is marked as owner judgement. An agent never reports it closed.

The current gates for Lattice itself are G1 to G7 in `docs/course.md`: any repo, ask a question, risky work runs, parks clear themselves, no shell, host, proportion. They are the milestones until the owner sets new ones.

Testing follows the same idea. One end-to-end proof per behaviour through the real entry point, with one bad input. Unit tests only for pure decision tables. No mocks of our own code.

## How agents work and what code is judged by

Every agent follows the Task Execution Protocol, and every change is judged by the Code Rules. Both apply in any repo. The full text ships as skills (see Packaging); this is the summary.

**Task Execution Protocol.** Complete the requested task correctly, with the minimum necessary work, then stop.

1. Work only toward the requested outcome. Don't reinterpret, expand or improve it.
2. Make the smallest correct change. Reuse what exists.
3. No unrelated refactors, optimisations, abstractions, dependencies, features or docs.
4. Investigate only what the task needs, then stop researching.
5. Run from investigation to verification without pausing for approvals you don't need.
6. Every action advances a criterion, clears a blocker or verifies correctness.
7. When an approach fails, diagnose it. Don't retry the same thing without new evidence. Escalate a real blocker instead of looping.
8. Meet the requirements and verify them. No speculative edge cases.
9. When every criterion is met, stop.
10. Report what was done, what was verified and what is blocked. Propose nothing unasked.

Before each action: is it necessary, is it the simplest path, and is it in scope? If not, skip it.

**Code Rules.**

1. **The simple way.** Of two designs that meet the criteria, take the one with less mechanism.
2. **One general mechanism.** No branch per edge case; refuse what the general case doesn't cover at the boundary.
3. **Flat control flow.** Early returns, no nested conditionals, no nested error handling. Catch only an error you can handle, where it is raised.
4. **Small functions and files.** One job each. Split when a second job appears.
5. **Every test earns its place.** One end-to-end proof per behaviour with one bad input; unit tests only for pure decision tables.
6. **Line count is not a measure.** Rules 1 to 5 are.
7. **Cut over; never fork.** A change replaces the old path and deletes it in the same change; no switch, environment variable or option chooses between old and new. Addresses, credentials, paths, limits, a published library's deprecation period and a data or wire format still in use are not this rule.

## The owner's job and the boundaries

The owner's whole job:

- write asks, and approve the gates and thresholds that define done;
- press Publish, which approves the verified head;
- judge the few goals no gate can measure;
- answer the occasional push;
- do the owner-only actions: secrets, workflow-file merges and repo rules (published, verified work reaches production through the repo's own deploy on push, and a failed deploy run is pushed to you);
- read the daily digest, which leads with the gates and the latest audit.

Agent sessions never hold production credentials, handle secrets, sign-ins or trades, or deploy. Every repo has rulesets with no bypass. Workflow, CODEOWNERS and gate changes go to the owner. A blocking question parks only its own issue; everything else keeps moving.

## Packaging: skills and AGENTS.md

The rules ship as files in two layers. Portable skills say how any agent works, in any repo. Each repo's `AGENTS.md` says what that repo is. An agent loads only its role's skills plus the repo's `AGENTS.md`, so nobody carries the whole vision in context.

The skills library reuses what already exists. Skills are written and kept in this repo under `lattice/ai_skills/`, pinned by sha256 in `PIN.json`. Lattice is a standalone Python and React project that runs on a Mac, and depends on no second repo. The dispatcher refuses to launch an agent if a pinned file has changed. Agents building Lattice and agents Lattice runs elsewhere read the same pinned copy.

| File | Status | Loaded by | Holds |
| --- | --- | --- | --- |
| `execution-protocol` skill | New | Every agent | The Task Execution Protocol and the decision rule |
| `code-rules` skill | New | Planner, critic, builder, verifier, auditor | The seven Code Rules, with one example of each break |
| `plan-work` skill | Exists | Planner, critic | Recon, the split into leaves, routing to build, plan or answer |
| `build` skill | Exists | Builder | One leaf to one PR |
| `verify` skill | Exists as a brief; becomes a skill | Verifier | Real entry point, one bad input, scope and rule check, proof record |
| `answer` skill | Exists as the oracle stage | Answerer (planner role) | A cited answer, no PR |
| `audit` skill | New; absorbs `course-check direction` | Auditor | The three-part milestone audit and its finding format |
| `orchestrate` skill | New | Orchestrator | The milestone cycle and the context rule: summaries only |
| `AGENTS.md` in lattice | Rewrite | Agents working on Lattice | A short version of this doc, plus the repo's commands and conventions |
| `docs/course.md` in lattice | Trim | Orchestrator, auditor | Lattice's own goal, gates G1 to G7 and evidence sources; the protocol and rules move to skills |
| `AGENTS.md` in a target repo | The repo's own | Agents working there | That repo's commands and conventions. Lattice never writes it. |
| Repo profile | Planned | Dispatcher | Install command, path prepend, owner paths, and the path to that repo's goal file, if any |

The split means:

- **Building Lattice:** an agent reads lattice's `AGENTS.md` and its role skills. The vision is in `AGENTS.md` because Lattice is the product being built.
- **Lattice working in another repo:** an agent reads that repo's `AGENTS.md` and its role skills. It does not load Lattice's vision; it needs only how to do its job and what the repo is.
- **One source of truth.** Every rule exists in exactly one file. `AGENTS.md` links to a skill rather than copying it.
- **Size.** Always-on text stays under the existing budget of about 5 KB per repo. A skill is loaded only by the roles that use it.

## Owner decisions

Decided:

- **Who the orchestrator is.** Decided 2026-11-15: no long-running LLM. A fresh PM agent runs on code-chosen events, and the dispatcher is the long-running part.
- **Where skills are written.** Decided 2026-11-15: the source moves into lattice, and the second repo is dropped.
- **Build order.** Decided 2026-11-15: break the work up in Linear, fundamentals first. Each module is built and assessed alone before anything integrates it.
- **Out of quota and multi-executor routing.** Decided 2026-11-15, expanded 2026-11-25: callers invoke one executor-agnostic `AgentService` across Claude, Codex and Google Antigravity; cross-family critique/verification and automatic quota failover happen inside the service without stage callers knowing the executor.
- **Publish, not autonomous merge.** Decided 2026-12-16 (replaces the 2026-11-25 autonomous merge): Lattice opens the owner's folder and delivers a branch there, from the default branch freshly fetched. It writes to GitHub only when the owner presses Publish, which opens the PR, fixes red checks and conflicts itself, stops for a fix that changes CI files until the next press, and merges at the head it checked. Nothing merges by itself.
- **SWE-team backlog grooming.** Decided 2026-11-25: audit findings, PR file overlaps and periodic staleness post automated comments on `backlog` issues (`notify_pm`), and the PM agent triages them (`promote` to `todo`, `comment`, `defer` with `review_after`, or `close` as `stale`/`superseded`/`duplicate`).
- **Model-sized scope and timelines.** Decided 2026-11-25: lifted the hard 3-block / depth-1 ceiling so the planner sizes asks up to `maxBlocks` (default 7) with recursive `split: true` sub-planning (`maxDepth` up to 3) and projects wave-based timelines onto issues, configurable in the UI.
- **The PM.** Decided 2026-11-15: the broader role. The shepherd answers agents' questions, runs as PM on code-chosen events, and proposes; the dispatcher applies its proposals inside the envelope. When a block needs splitting, the shepherd sends it back to the planner rather than splitting it itself.
- **`decide()`.** Decided 2026-11-15, as recommended: it starts on a cheap structured call through the router, and every decision is logged. A hosted decision model is tried behind the same interface only once the logged decisions give a labelled set to judge it against.
- **Who Lattice is for.** Decided 2026-11-15: only the owner, for now. Strangers' repos are out of scope.
- **What Lattice is and where it runs.** Decided 2026-11-15: a standalone Python and React project, running on the owner's Mac.
- **Retiring the old documents.** Decided 2026-11-15, in the cleanup: the four documents are superseded and deleted. What they held that is still worth keeping is in the history (see Status).
- **The TypeScript system.** Decided 2026-11-15, in the cleanup: deleted now, not kept as legacy.

Still open:

- **Auditor's reach.** The old documents disagree. One lets the auditor requeue, pause and stop runs itself. The other files findings to Backlog until you press Run. Proposed: correctness findings run automatically before the next milestone; everything else goes to Backlog.
- **Milestone audits in other repos.** Proposed: on by default. A repo with no goal file gets the black-box and engineering-quality parts, but no course part.
