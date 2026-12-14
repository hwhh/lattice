import type { LeafState, Trace, WorkLeaf } from "@/lib/api-types";
import { isResolvedStatus } from "./model";
import { parkWord, partPark, reworded } from "./story";
import { blockedBy, whereWord, type Titles } from "./words";

/** `via` names the blocker the edge was read from: the part itself, or the group it stands for. */
export type RouteEdge = { from: string; to: string; via?: string };

const byIdentifier = (a: string, b: string) => a.localeCompare(b, undefined, { numeric: true });

/**
 * Parts in columns by longest-path depth (Kahn's algorithm), blocker before dependent, each column by identifier.
 * Edges with an end outside `ids`, and self-loops, are ignored. Parts left over by a cycle share one last column.
 */
export function routeColumns(ids: readonly string[], edges: readonly RouteEdge[]): string[][] {
  const nodes = [...new Set(ids)].sort(byIdentifier);
  const dependents = new Map(nodes.map((id) => [id, new Set<string>()]));
  for (const { from, to } of edges) if (from !== to && dependents.has(to)) dependents.get(from)?.add(to);
  const waiting = new Map(nodes.map((id) => [id, 0]));
  for (const targets of dependents.values()) for (const to of targets) waiting.set(to, waiting.get(to)! + 1);

  const depth = new Map<string, number>();
  const queue = nodes.filter((id) => waiting.get(id) === 0);
  for (const id of queue) depth.set(id, 0);
  for (let i = 0; i < queue.length; i++) {
    const from = queue[i];
    for (const to of dependents.get(from)!) {
      depth.set(to, Math.max(depth.get(to) ?? 0, depth.get(from)! + 1));
      waiting.set(to, waiting.get(to)! - 1);
      if (waiting.get(to) === 0) queue.push(to);
    }
  }

  const columns: string[][] = [];
  for (const id of queue) (columns[depth.get(id)!] ??= []).push(id);
  const cycle = nodes.filter((id) => waiting.get(id)! > 0);
  if (cycle.length) columns.push(cycle);
  return columns.map((column) => column.sort(byIdentifier));
}

/** How a part reads: "Merged" or "Done", or its stage and state, then what it still waits on. */
function stateText(part: WorkLeaf, live: boolean, titles: Titles): string {
  if (part.state === "done" || (part.state === "blocked" && !part.blockedBy.length)) return part.reason.label;
  if (part.state === "blocked") return blockedBy(part.blockedBy, titles);
  const where = whereWord(part, live);
  return part.blockedBy.length ? `${where} · ${blockedBy(part.blockedBy, titles)}` : where;
}

/** A part's glyph: parked for the owner only when its park needs them, else stopped or waiting. */
export const partGlyph = (parks: Pick<Trace, "parks">, part: WorkLeaf): LeafState =>
  part.state === "needs-you" && parkWord(partPark(parks, part)) !== "Needs you" ? "blocked" : part.state;

/** A part's glyph and the words that go with it. */
export function partView(parks: Pick<Trace, "parks">, part: WorkLeaf, live: boolean, titles: Titles): { glyph: LeafState; line: string } {
  const glyph = partGlyph(parks, part);
  return { glyph, line: glyph === part.state ? stateText(part, live, titles) : reworded(part.reason.label, parkWord(partPark(parks, part))) };
}

/**
 * The direct children in wave columns. Children in a dependency cycle (`linked`) share one column, so a cycle never leaves a column of its own;
 * whatever waits on any of them comes after.
 */
export function childColumns(children: readonly { identifier: string; linked: readonly string[] }[], edges: readonly { issue: string; dependsOn: string }[]): string[][] {
  const together = new Map(children.map(({ identifier, linked }) => [identifier, [identifier, ...linked].sort(byIdentifier)]));
  const head = (id: string) => together.get(id)?.[0] ?? id;
  const heads = [...new Set(children.map(({ identifier }) => head(identifier)))];
  return routeColumns(heads, edges.map(({ issue, dependsOn }) => ({ from: head(dependsOn), to: head(issue) }))).map((column) => column.flatMap((id) => together.get(id)!));
}

type Run = Trace["runs"][number];

const ROLE: Record<Run["stage"], string> = { plan: "Planner", build: "Builder", verify: "Verifier", merge: "Merge step", answer: "Answerer" };

/** An ask page with a run open in its sheet; `owner` is the run's own issue, named only when it is not the page's (a part's run). */
export const runHref = (page: string, owner: string, claim: string, session?: string) =>
  `/issues/${encodeURIComponent(page)}?${new URLSearchParams({ run: claim, ...(owner === page ? {} : { of: owner }), ...(session ? { session } : {}) })}`;

/** An ask page with one of its parts open in its sheet. */
export const partHref = (page: string, part: string) => `/issues/${encodeURIComponent(page)}?${new URLSearchParams({ part })}`;

/** An agent's role, numbered when the same stage ran more than once on the issue. */
export function runTitle(runs: readonly Run[], run: Run): string {
  const same = runs.filter((other) => other.stage === run.stage);
  return same.length > 1 ? `${ROLE[run.stage]} · try ${same.indexOf(run) + 1}` : ROLE[run.stage];
}

/** What the plan says in structured form, whichever way it was recorded; null for no plan or one that could not be read. */
export function planParts(plan: Trace["plan"]) {
  if (!plan) return null;
  if ("goal" in plan) return plan;
  if ("scope" in plan) return { ...plan.scope, chunks: [] };
  return null;
}

/** What a piece of work is for: the plan's one chunk, else the plan's goal, else the issue's title. */
export function taskOf(trace: Pick<Trace, "plan" | "issue">): string {
  const parts = planParts(trace.plan);
  if (parts?.chunks.length === 1) return parts.chunks[0].title;
  return parts?.goal || trace.issue.title;
}

/** What an agent of this stage was asked to do. */
export function runTask(run: Run): string {
  if (run.stage === "plan") return "Plan it";
  if (run.stage === "build") return "Build it";
  if (run.stage === "answer") return "Answer the question";
  if (run.stage === "merge") return "Merge it";
  return run.liveCheck ? "Check it live" : "Check it against Done when";
}

/** Consecutive runs of one stage that ended the same way, as one row on the latest of them. */
export type RunGroup = { run: Run; count: number };

export function groupRuns(trace: Pick<Trace, "parks" | "liveness">, runs: readonly Run[]): RunGroup[] {
  const groups: (RunGroup & { key: string })[] = [];
  for (const run of runs) {
    const key = `${run.stage}|${run.liveCheck}|${runView(trace, run).label}`;
    const last = groups.at(-1);
    if (last?.key === key) { last.run = run; last.count++; } else groups.push({ key, run, count: 1 });
  }
  return groups;
}

/** A row's title: the task, then how many tries when the stage ran more than once. */
export function groupTitle(trace: Pick<Trace, "runs">, { run, count }: RunGroup): string {
  const task = runTask(run);
  if (count > 1) return `${task} · ${count} tries`;
  const same = trace.runs.filter((other) => other.stage === run.stage && other.liveCheck === run.liveCheck);
  return same.length > 1 ? `${task} · try ${same.indexOf(run) + 1}` : task;
}

/** A run's glyph and words. Active reads "Running" only while the controller reports in, else "Claimed"; a past park reads as a stopped attempt. */
export function runView(trace: Pick<Trace, "parks" | "liveness">, run: Run): { glyph: LeafState; label: string } {
  const park = trace.parks.find((open) => open.claimId === run.id);
  if (run.state === "active") return { glyph: "running", label: trace.liveness === "live" ? run.view.label : "Claimed" };
  const parked = run.view.class === "needs-you";
  if (parked && parkWord(park) === "Needs you") return { glyph: "needs-you", label: run.view.label };
  const done = run.state === "completed" && run.view.class !== "rework" && run.view.class !== "replan";
  const label = parked ? reworded(run.view.label, parkWord(park)) : run.view.label;
  return { glyph: done ? "done" : "blocked", label };
}

/** The Plan stop: done once the ask has a plan. */
export const planState = (trace: Pick<Trace, "plan">): LeafState => (trace.plan ? "done" : "queued");

/** The ask is planning: at its plan stage and not done or canceled (a cancel keeps the stage). Settling a plan moves the leaf past
 * it in the same write, so a plan shown while the leaf is at plan is an earlier one and the ask is planning again. */
export const isPlanning = (trace: Pick<Trace, "leaf" | "issue">): boolean => trace.leaf.stage === "plan" && !isResolvedStatus(trace.issue.status);

/** The All together stop: done when every part that still counts is done. */
export function allTogetherState(trace: Pick<Trace, "children">): LeafState {
  const counted = trace.children.filter((part) => !part.canceled);
  return counted.length > 0 && counted.every((part) => part.state === "done") ? "done" : "queued";
}

/** Whether a live check can happen for this ask: not for a leaf part (its parent's verify covers it) nor an ask that ends at the answer stage, unless a live run exists. */
export function hasLiveCheck(trace: Pick<Trace, "runs" | "ancestors" | "children" | "leaf">): boolean {
  if (trace.runs.some((run) => run.liveCheck)) return true;
  if (trace.ancestors.length > 0 && trace.children.length === 0) return false;
  return trace.leaf.stage !== "answer" && !trace.runs.some((run) => run.stage === "answer");
}

/** The ask's own live check, from the current proof and the live verify runs: a running live verify wins, then a live verify that closed the ask, while it stays closed (stopped), then the proof (failed; met only when a live verify made it, not the verify before the merge); done by hand with no proof has no result; else queued. `word` is what follows "Live check · ". */
export function liveCheck(trace: Pick<Trace, "runs" | "proof" | "issue" | "latestRunId">): { state: LeafState; word: string; runId?: string } {
  const active = trace.runs.findLast((run) => run.liveCheck && run.state === "active");
  if (active) return { state: "running", word: "running", runId: active.id };
  const closed = trace.issue.status === "canceled" && trace.runs.find((run) => run.id === trace.latestRunId && run.liveCheck && run.view.class === "closed");
  if (closed) return { state: "blocked", word: "closed", runId: closed.id };
  const { proof } = trace;
  if (proof?.state === "failed") return { state: "blocked", word: "failed", runId: proof.runId }; // it waits on its repair, not on you
  if (proof?.state === "met" && trace.runs.some((run) => run.liveCheck && run.id === proof.runId)) return { state: "done", word: "passed", runId: proof.runId };
  if (trace.issue.status === "done") return { state: "queued", word: "no result" };
  return { state: "queued", word: "queued" };
}

/** The runs that did the ask's own work (not the plan or the live check). */
export const workRuns = (runs: readonly Run[]) => runs.filter((run) => run.stage === "build" || run.stage === "merge" || run.stage === "answer" || (run.stage === "verify" && !run.liveCheck));

/** How the ask's own work reads. With parts, its leaf waits on them while its own runs say how its work ended, so the latest of those speak. */
export function workView(trace: Pick<Trace, "children" | "runs" | "parks" | "liveness" | "leaf" | "issue">, titles: Titles): { glyph: LeafState; line: string } {
  if (isPlanning(trace)) return { glyph: "queued", line: "Waiting for the plan" };
  const latest = trace.children.length > 0 ? workRuns(trace.runs).at(-1) : undefined;
  if (latest) {
    const { glyph, label } = runView(trace, latest);
    return { glyph, line: label };
  }
  return partView(trace, trace.leaf, trace.liveness === "live", titles);
}
