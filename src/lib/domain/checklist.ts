import type { LeafState, Trace } from "@/lib/api-types";
import { childColumns, hasLiveCheck, isPlanning, liveCheck, partHref, partView, runHref } from "./route";
import { firstSentence, outcome, parkWord, partPark } from "./story";
import { working } from "./words";

/** One row of the checklist; `why` is the reason a part was sent back, under its row; `todo` a part that waits for others, as a queued one does; `open` a group under way, never folded as to come. */
export type Item = { key: string; title: string; glyph: LeafState; word: string; href?: string; why?: string; todo?: boolean; open?: boolean };

/** The card: what the plan said, then the rows. */
export type Checklist = { intro: { text: string; href: string } | null; items: Item[] };

type Leaf = Trace["leaf"];
type Run = Trace["runs"][number];

/** The short word at the end of a row: what is happening, or why nothing is. Nothing for work that is done or has not started. */
function wordOf(trace: Trace, part: Leaf, glyph: LeafState): string {
  if (glyph === "running") return trace.liveness === "live" ? working(part.stage) : "claimed";
  if (glyph === "needs-you") return "needs you";
  if (glyph === "paused") return "paused";
  if (glyph !== "blocked") return "";
  // A part that waits for others has not started, like any row to come.
  if (part.blockedBy.length) return "";
  return parkWord(partPark(trace, part)) === "Waiting" ? "waiting" : "stopped";
}

/** Why the latest attempt of this part (null: the ask itself) was sent back, as one sentence. */
function sentBack({ story }: Trace, part: string | null): string | undefined {
  const event = story.findLast((item) => item.kind === "attempt" && item.outcome === "sent-back" && (item.part?.identifier ?? null) === part);
  return event?.kind === "attempt" && event.why ? `Sent back: ${firstSentence(event.why)}` : undefined;
}

function partItem(trace: Trace, part: Leaf): Item {
  const { glyph } = partView(trace, part, trace.liveness === "live", (id) => id);
  const why = glyph === "done" ? undefined : sentBack(trace, part.identifier);
  const waiting = glyph === "blocked" && part.reason.class === "status";
  // A group whose parts are open ("Waiting on 2 sub-issues") with nothing else to wait for. The trace does not say whose a part further down is, so any
  // that runs there counts as this group's.
  const group = waiting && part.blockedBy.length === 0;
  const running = trace.liveness === "live" && trace.leaves.some((leaf) => leaf.state === "running" && !trace.children.some((child) => child.identifier === leaf.identifier));
  const href = partHref(trace.issue.identifier, part.identifier);
  if (group) return running ? { key: part.identifier, title: part.title, glyph: "running", word: "in progress", href, why, open: true } : { key: part.identifier, title: part.title, glyph: "queued", word: "", href, why, open: true };
  return { key: part.identifier, title: part.title, glyph, word: wordOf(trace, part, glyph), href, why, todo: glyph === "queued" || waiting };
}

const runLink = (trace: Trace, run: Run | undefined) => run && runHref(trace.issue.identifier, trace.issue.identifier, run.id);

const LIVE_WORDS: Record<string, string> = { running: "checking", failed: "failed", closed: "stopped" };

function liveItem(trace: Trace): Item {
  const { state, word, runId } = liveCheck(trace);
  const claimed = state === "running" && trace.liveness !== "live";
  return { key: "live-check", title: "Live check", glyph: state, word: claimed ? "claimed" : (LIVE_WORDS[word] ?? ""),
    href: runId ? runHref(trace.issue.identifier, trace.issue.identifier, runId) : undefined };
}

const STAGES = [["build", "Build"], ["verify", "Check"], ["merge", "Merge"]] as const;
const ORDER = ["plan", "build", "verify", "merge", "close"];

/** Plan (when one ran), Build, Check and Merge of a change that was not split: stages before the leaf's are done, its own has the leaf's state, later ones wait. */
function stageItems(trace: Trace): Item[] {
  const { leaf, runs, issue, story } = trace;
  // After the merge the ask is back at verify for its live check; the stages before it are over.
  // A merge run that only brought the branch up to date completes too and goes back to verify: the story says which ones landed.
  const merged = story.some((event) => !event.part && (event.kind === "merged" || (event.kind === "attempt" && event.outcome === "merged")));
  const at = issue.status === "done" || merged ? ORDER.length : ORDER.indexOf(leaf.stage ?? "");
  const { glyph } = partView(trace, leaf, trace.liveness === "live", (id) => id);
  const sentBackWhy = glyph === "done" ? undefined : sentBack(trace, null);
  const items = STAGES.map(([stage, title]): Item => {
    const index = ORDER.indexOf(stage);
    const own = index === at ? glyph : index < at ? "done" : "queued";
    const run = runs.findLast((item) => item.stage === stage && !item.liveCheck);
    return { key: stage, title, glyph: own, word: index === at ? wordOf(trace, leaf, glyph) : "", href: runLink(trace, run), why: stage === "build" && own !== "done" ? sentBackWhy : undefined };
  });
  const plan = runs.findLast((run) => run.stage === "plan");
  return plan ? [{ key: "plan", title: "Plan", glyph: "done", word: "", href: runLink(trace, plan) }, ...items] : items;
}

/** What the plan said, from the ask's newest plan event, with the link to it. */
function intro(trace: Trace): Checklist["intro"] {
  const event = trace.story.findLast((item) => item.kind === "planned" && !item.part);
  if (event?.kind !== "planned") return null;
  const parts = event.parts.length;
  const text = event.said ? firstSentence(outcome(event.said)) : parts > 1 ? `I split this into ${parts} parts.` : "I planned this as one piece of work.";
  return { text, href: runHref(trace.issue.identifier, trace.issue.identifier, event.runId) };
}

/** The ask's progress as one list; null for an ask that has none: a question, one not started from the backlog, or one canceled before it had a plan. */
export function checklist(trace: Trace): Checklist | null {
  const { issue, leaf, runs, children } = trace;
  if (leaf.stage === "answer" || runs.some((run) => run.stage === "answer")) return null;
  if ((issue.status === "backlog" && runs.length === 0) || (issue.status === "canceled" && !trace.plan)) return null;
  if (isPlanning(trace)) {
    const plan = runs.findLast((run) => run.stage === "plan");
    const { glyph } = partView(trace, leaf, trace.liveness === "live", (id) => id);
    return { intro: null, items: [{ key: "plan", title: "Plan", glyph, word: wordOf(trace, leaf, glyph), href: runLink(trace, plan) }] };
  }
  const byId = new Map(children.map((part) => [part.identifier, part]));
  const parts = children.length > 0 ? childColumns(children, trace.edges).flat().map((id) => byId.get(id)!).filter((part) => !part.canceled).map((part) => partItem(trace, part)) : stageItems(trace);
  const items = hasLiveCheck(trace) ? [...parts, liveItem(trace)] : parts;
  return items.length > 0 ? { intro: intro(trace), items } : null;
}

/** One claim that is running now: the issue it belongs to, what it does and since when. */
export type Working = { issue: string; claim: string; title: string; stage: string; since: string };

/**
 * What the team is doing now, only while it reports in: the parts that are running (the ask itself when it has none), and every open live check,
 * the ask's own and those of groups below it, which the parts leave out.
 */
export function workingNow(trace: Trace): Working[] {
  if (trace.liveness !== "live") return [];
  const leaves = trace.leaves.length > 0 ? trace.leaves : [trace.leaf];
  const parts = leaves.flatMap((part) => (part.state === "running" && part.claimId ? [{ issue: part.identifier, claim: part.claimId, title: part.title, stage: working(part.stage), since: part.since }] : []));
  const checks = trace.story.flatMap((event) => event.kind === "live-check" && event.outcome === "open" && !parts.some((part) => part.claim === event.runId)
    ? [{ issue: event.part?.identifier ?? trace.issue.identifier, claim: event.runId, title: event.part?.title ?? trace.issue.title, stage: "live check", since: event.at }] : []);
  return [...parts, ...checks];
}

/** A recorded tool call in plain words. */
export function stepWords({ name, detail }: { name: string; detail?: string }): string {
  switch (name) {
    case "Read": return detail ? `Reading ${detail}` : "Reading a file";
    case "Edit": case "Write": return detail ? `Editing ${detail}` : "Editing a file";
    case "Bash": return detail && detail !== "other" ? `Running ${detail}` : "Running a command";
    case "Grep": case "Glob": return "Searching the code";
    default: return "Working";
  }
}
