import type { Stage } from "@/contract/dispatch";
import type { ParkPriority, Trace, WorkLeaf } from "@/lib/api-types";
import { STATUS_LABELS } from "./model";
import { truncate, viewOutcome } from "./reasons";
import { blockedBy, whereWord, type Titles } from "./words";

/**
 * A request's story uses one line per state-changing event, composed from stored counts, reasons, PRs and times.
 */

/** The part of a plan an event belongs to; null for the request itself. */
type StoryPart = { identifier: string; title: string } | null;

/** One question an owner park asked, and its answer once given. */
interface StoryItem {
  q: string;
  answer: string | null;
  /** Set when Lattice's own decision answered this question and still stands; null otherwise. */
  decided?: { why: string | null } | null;
}

export type StoryEvent = {
  /** What the agent said it did, in its own plain words; null or absent when it said nothing usable. */
  said?: string | null;
  /** The event's runs that have a stored transcript, in order, each with the issue that owns it: a run shown on another issue's row is read under its own. The transcript itself is owner-only. */
  transcripts: { claim: string; issue: string }[];
} & (
  | {
      kind: "scoped" | "asked" | "answered";
      at: string;
      part: StoryPart;
      runId: string;
      stage: Stage;
      items: StoryItem[];
      by: "owner" | "oracle" | null;
      why: string | null;
      /** Consecutive answered parks of the same step, folded into this one. */
      count?: number;
    }
  /** A wait that cleared by itself (CI, GitHub), never a question. `threadRows` folds consecutive ones into the latest: `count` of them, each cause once in `whys`. */
  | { kind: "waiting"; at: string; part: StoryPart; runId: string; stage: Stage; why: string; whys?: string[]; count?: number }
  | { kind: "planned"; at: string; part: StoryPart; runId: string; parts: string[] }
  | {
      kind: "attempt";
      at: string;
      part: StoryPart;
      /** The part's attempt number of the first folded attempt, from 1. */
      number: number;
      /** Consecutive attempts of the same part sent back for the same reason, folded into this one. */
      count: number;
      pr: number | null;
      built: { ms: number; runId: string };
      verified: { verdict: "verified" | "rework"; runId: string } | null;
      outcome: "merged" | "sent-back" | "open";
      /** Which step sent it back. */
      by: "verify" | "merge" | null;
      why: string | null;
      runIds: string[];
      /** The stage of a claim held before the attempt built anything. */
      working?: "build" | "verify" | "merge";
    }
  | { kind: "replanned"; at: string; part: StoryPart; runId: string; why: string | null }
  | { kind: "merged"; at: string; part: StoryPart; runId: string; pr: number | null }
  | { kind: "live-check"; at: string; part: StoryPart; runId: string; outcome: "open" | "passed" | "failed"; why: string | null }
  | { kind: "answered-question"; at: string; part: StoryPart; runId: string }
  | { kind: "closed"; at: string; part: StoryPart; runId: string; stage: Stage; why: string }
  | { kind: "canceled" | "done"; at: string; part: StoryPart }
);

/** The longest `why` line, ellipsis included. */
const WHY_MAX = 160;

/** A summary's outcome: its first line with any text left after the bold marks are removed, as plain text. An old one-line summary is returned whole. */
export function outcome(said: string): string {
  return said.split("\n").map((text) => text.replaceAll("**", "").trim()).find(Boolean) ?? "";
}

/** The ask's pull requests, its parts' too, that the merge step recorded as merged; one closed or replaced is not among them. */
export function mergedPrs({ story, prs }: Pick<Trace, "story" | "prs">): Trace["prs"] {
  const merged = new Set(story.map((event) => (event.kind === "merged" || (event.kind === "attempt" && event.outcome === "merged") ? event.pr : null)));
  return prs.filter((pr) => merged.has(pr.number));
}

/** The first sentence of a reason on one line, cut to `max` characters with an ellipsis. */
export function firstSentence(text: string, max = WHY_MAX): string {
  const line = text.replace(/\s+/g, " ").trim();
  const sentence = /^.*?[.!?](?=\s|$)/.exec(line)?.[0] ?? line;
  return truncate(sentence, max) === sentence ? sentence : `${truncate(sentence, max - 1).trimEnd()}…`;
}

/** How the ask page words a park, as the rest of the app does: a current P0 park, or one with a question to answer, needs the owner; a P3 park (CI or main not green) waits and clears by itself; any other, or one no longer current, is stopped. */
export type ParkWord = "Needs you" | "Waiting" | "Stopped";
export const parkWord = (park: { priority: ParkPriority; questions?: readonly unknown[] } | undefined): ParkWord =>
  park?.priority === "P3" ? "Waiting" : park?.priority === "P0" || park?.questions?.length ? "Needs you" : "Stopped";

/** The current park of a part, if it has one. */
export const partPark = ({ parks }: Pick<Trace, "parks">, part: WorkLeaf) => parks.find((park) => park.identifier === part.identifier);

/** A part asks the owner when its current park needs them. */
export const asksOwner = (trace: Pick<Trace, "parks">, part: WorkLeaf) => part.state === "needs-you" && parkWord(partPark(trace, part)) === "Needs you";

/** The text of a parked line, "Needs you · why", reworded for a park that waits ("Waiting") or is stopped ("Stopped"). */
export const reworded = (label: string, word: ParkWord | "Waiting for you") => label.replace(/^Needs you · /, label.startsWith(`Needs you · ${word} `) ? "" : `${word} · `);

/**
 * The ask's status line: its parts counted by where they stand, then how the ask itself stands once they are all done; with no parts, only the latter.
 * A canceled ask says so (its trace leaf still reads as queued). Work counts as in progress only while the team reports in; otherwise it reads as claimed.
 */
export function askStatus({ issue, leaf, children: all, parks, liveness }: Pick<Trace, "issue" | "leaf" | "children" | "parks" | "liveness">, titles: Titles): string {
  if (issue.status === "canceled") return `${STATUS_LABELS.canceled}.`;
  const own = `${leaf.state === "needs-you" ? reworded(leaf.reason.label, asksOwner({ parks }, leaf) ? "Waiting for you" : parkWord(partPark({ parks }, leaf))) : leaf.state === "running" && liveness !== "live" ? whereWord(leaf, false) : leaf.state === "blocked" && leaf.blockedBy.length > 0 ? blockedBy(leaf.blockedBy, titles) : viewOutcome(leaf.reason)}.`;
  const children = all.filter((part) => !part.canceled); // a canceled part is not left to do
  if (children.length === 0) return own;
  const count = (state: WorkLeaf["state"]) => children.filter((part) => part.state === state).length;
  const done = count("done"), running = liveness === "live" ? count("running") : 0, waiting = parks.filter((park) => park.identifier !== leaf.identifier && parkWord(park) === "Needs you").length;
  const held = children.find((part) => part.reason.class === "usage-hold");
  const tally = `${done} of ${children.length} ${children.length === 1 ? "part" : "parts"} done${running ? `, ${running} in progress` : ""}.${waiting ? ` ${waiting} waiting for you.` : ""}${held ? ` ${viewOutcome(held.reason)}.` : ""}`;
  // Once every part is done the ask itself moves: its own check, a question on it, then its close.
  return done === children.length && issue.status !== "done" ? `${tally} ${own}` : tally;
}

export const AGENT: Record<Stage, string> = { plan: "The planner", build: "The builder", verify: "The verifier", merge: "The merge step", answer: "The answerer" };
export const NOT_REPORTING = "claimed, but the team is not reporting in";
