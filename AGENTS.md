<!-- BEGIN:nextjs-agent-rules -->

## This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` (resolved from this file's directory; in monorepos the `next` package may not be visible from the repo root) before writing any code. Heed deprecation notices.

This block is written and re-added by `next dev` — verify at `node_modules/next/dist/server/lib/generate-agent-files.js`. Removing it from a diff only re-creates the uncommitted change; committing it with your work keeps the tree clean.

<!-- END:nextjs-agent-rules -->

## Lattice

Lattice is a software engineering team in a box for the owner's repos: a standalone Python and React project that runs on the owner's Mac. An ask or a question goes in; a verified change on a branch in the owner's folder, or a cited answer, comes out. Lattice writes to GitHub only when the owner presses Publish, and nothing merges by itself.

- A deterministic dispatcher (plain code, no LLM) moves each issue through scope, plan, build, verify and merge (the merge stage puts the verified head on the ask's branch in the folder). Lattice holds all state.
- Work is a dependency graph of small blocks, split recursively until each block is one PR. Independent blocks run in parallel, the rest foundations first. Each block is proven alone, and the parent is verified again on main once its blocks are combined.
- Agents are throwaway, one job each, started through one router that picks Claude or Codex by role, difficulty and remaining quota. Planning and critique use frontier models; the critic comes from the other provider.
- Agents share findings through a context store and can ask the shepherd (the PM), a fresh agent per call whose memory is Lattice. The dispatcher works like an autopilot: control laws in code move its parameters inside limits the owner sets.
- Small judgements go through `decide()`: fixed options, a confidence, every decision logged. Code acts only above a threshold.
- Priorities, in order: correct, self-healing, autonomous, fast. KISS, small isolated modules, no premature optimisation, reuse first; context is a budget.
- Done means a gate passes on main, with a bad input. Every milestone ends with an audit: black box, engineering quality, course.
- The owner writes asks, owns the gates and thresholds, answers pushes, and does the owner-only actions (secrets, workflow files, repo rules). Published, verified work reaches production through the repo's own deploy; agent sessions never hold production credentials or deploy.

Every agent follows the [Task Execution Protocol](lattice/ai_skills/skills/execution-protocol/SKILL.md), and every change is judged by the [Code Rules](lattice/ai_skills/skills/code-rules/SKILL.md).

## Rules for this repo

- Gate: `pnpm check` (eslint, tsc, next build) and `bash tests/reference/run.sh` (ruff, import-linter, then every proof in `tests/reference`).
- Reviewer check: `main-gate`
- CI: `main-gate` is this repo's one required check (`.github/workflows/main.yml`). Lattice's own project is a folder, so its changes wait on a branch until the owner presses Publish.
- The React UI in `src/` fetches relative `/api/*` paths, which only the Python API (`lattice/api`) serves. `pnpm build` exports it (`output: "export"`, so no server code in `src/app`) and `python -m lattice.api --ui-dir` serves the export on the API's origin. Dynamic routes have one `_` page and read their reference from `usePathname()`.
- Client components that read `useSearchParams`/`usePathname` must render inside `<Suspense>`, or prerendering fails.
- Layout-level client components (sidebar) must not eagerly fetch a query that a page renders. A page streams after its layout boundaries, and TanStack Query hydrates from the live cache (`useSyncExternalStore` uses it as the server snapshot). If the layout already fetched the same key, the page hydrates with data the server HTML never had, and React reports a hydration mismatch. Fetch on the page that renders it instead.
- Schema migrations in `lattice/state/migrations.py` are expand-only and append-only. `open_db` (`lattice/state/database.py`) refuses a database newer than the code unless this process already had it open, and there is no downgrade, so a code revert keeps the migration strings.
- All writes go through `write()` in `lattice/state/workflow.py`: one IMMEDIATE transaction with a frozen clock, then lease sweep and readiness reconcile. Readiness and cycle rules live once in `WorkGraph` (`lattice/domain/graph.py`).
- Station glyphs (a part's state on the route) come from `StationGlyph` in `src/components/workspace/route.tsx`. Do not restyle them per view.
- User-facing agent text (answers, plans, questions, replies, comments, transcripts) renders as Markdown via `Markdown` (`src/components/ai-elements/markdown.tsx`) with Mermaid diagram support (` ```mermaid ` fenced code blocks).

## Course

- Goal, 2026-11-05: a Codex/Claude replacement deployable in any repo that answers questions and executes like a SWE team. Gates G1–G7 with their bad inputs, the priorities (correct → self-healing → autonomous → fast) and the live evidence sources are in `docs/course.md`.
- `course-check direction` runs at every wave boundary and before every deploy; `course-check proof` before any chunk is called done. Verdicts go on the course tracking issue, proof records on the chunk's ticket.
