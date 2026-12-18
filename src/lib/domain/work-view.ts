import type { AskRow, Board, Work } from "@/lib/api-types";
import { STAGE_VERBS, truncate } from "./reasons";
import { formatDuration } from "./runs";
import { parkWord, reworded } from "./story";
import { blockedBy, titlesOf } from "./words";

/** The stages with a lane, in pipeline order. */
const LANE_STAGES = ["plan", "build", "verify", "merge", "answer"] as const;

/** The project an issue belongs to, from its identifier: "LAT" for "LAT-12". */
export const projectKeyOf = (identifier: string) => identifier.slice(0, identifier.lastIndexOf("-"));

/** Whether a string is an issue identifier, `KEY-12`: the only shape a project key and issue number can form. */
export const isIssueRef = (ref: string) => /^[A-Za-z][A-Za-z0-9]*-\d+$/.test(ref);

/** A path segment as an upper-case key; null when it is not valid percent-encoding. */
export function decodeKey(segment: string): string | null {
  try {
    return decodeURIComponent(segment).toUpperCase();
  } catch {
    return null;
  }
}

/** Whether a board issue is an ask: no ask holds it as a part, and none is finished by publishing it. */
export const isAsk = (issue: Pick<Board["issues"][number], "parentId" | "publishFor">) => issue.parentId === null && !issue.publishFor;

/** The longest ask title, ellipsis included. */
const ASK_TITLE_MAX = 120;

/** An ask's title: its first non-empty line, whitespace collapsed, cut to 120 characters with an ellipsis. */
export function askTitle(text: string): string {
  const line = text.split(/\r?\n/).map((part) => part.replace(/\s+/g, " ").trim()).find(Boolean) ?? "";
  return truncate(line, ASK_TITLE_MAX) === line ? line : `${truncate(line, ASK_TITLE_MAX - 1)}…`;
}

/**
 * The open asks as the sidebar shows them. The server marks every parked ask "needs-you", but `parkWord` says which parks, on the ask or one of its parts, need the owner;
 * any other parked ask is shown as blocked, its line reworded to "Waiting" or "Stopped". A line that names what the ask waits on ("Blocked by LAT-1, LAT-2") names it by title.
 */
export function openAsks(work: Pick<Work, "asks" | "desk" | "lanes">): (AskRow & { needsOwner: boolean })[] {
  const items = work.desk.flatMap((group) => group.items.map((item) => ({ id: item.ask?.identifier ?? item.identifier, park: item })));
  const titles = titlesOf(work);
  return work.asks.open.map((row) => {
    const ask = { ...row, reason: { ...row.reason, label: row.reason.label.replace(/^Blocked by (.+)$/, (_, ids: string) => blockedBy(ids.split(", "), titles)) } };
    const own = items.filter((item) => item.id === ask.identifier);
    if (own.some((item) => parkWord(item.park) === "Needs you")) return { ...ask, needsOwner: true };
    if (ask.state !== "needs-you") return { ...ask, needsOwner: false };
    // It waits only when every park clears by itself. The server's tally "K need you" is reworded with the leading "Needs you · ".
    const word = parkWord(own.length > 0 && own.every((item) => parkWord(item.park) === "Waiting") ? own[0].park : undefined);
    const label = reworded(ask.reason.label, word).replace(/(\d+) need you(?= · |$)/, `$1 ${word.toLowerCase()}`);
    return { ...ask, needsOwner: false, state: "blocked", reason: { ...ask.reason, label } };
  });
}

/**
 * A project's finished asks from its own board, newest first: every done root that went to agents (it has a stage, or
 * was claimed), and every canceled root that agents worked on, failed or stopped (`closed`). The work view's done list is
 * the newest few across all projects, so a quiet project would drop out of it.
 */
export function finishedAsks<T extends Pick<Board["issues"][number], "parentId" | "publishFor" | "status" | "stage" | "leaf" | "closed" | "completedAt" | "updatedAt">>(issues: T[]): T[] {
  const at = (issue: T) => Date.parse(issue.completedAt ?? issue.updatedAt);
  const done = (issue: T) => issue.status === "done" && (issue.stage !== null || issue.leaf?.claimed === true);
  return issues.filter((issue) => isAsk(issue) && (done(issue) || issue.closed !== null)).sort((a, b) => at(b) - at(a));
}

/** Open asks with work actually running, not merely queued, blocked or paused. */
export const runningAsks = (work: Pick<Work, "asks">): AskRow[] =>
  work.asks.open.filter((ask) => ask.state === "running" || (ask.progress?.running ?? 0) > 0);

const join = (parts: (string | null | false | undefined)[]) => parts.filter(Boolean).join(" · ");

/** An ask's one line under its title: where it stands, or how it ended, with its PR. The server already words a silent controller's claim. */
export function askLine(ask: Pick<AskRow, "kind" | "state" | "reason" | "pr">): string {
  const pr = ask.pr !== null && `PR #${ask.pr}`;
  if (ask.state === "done") return ask.kind === "question" ? "Answered" : join(["Shipped", pr]);
  return join([ask.reason.label, pr]);
}

const span = (ms: number) => (ms >= 3_600_000 || ms < 60_000 ? formatDuration(ms) : `${Math.floor(ms / 60_000)}m`);

/** When a quota hold lifts; a missing or past time reads as already resuming. */
function resumesIn(holdUntil: string | null | undefined, now: number): string {
  const until = Date.parse(holdUntil ?? "");
  return Number.isNaN(until) || until <= now ? "resuming" : `resumes in ${span(until - now)}`;
}

type Team = Pick<Work, "pulse" | "quota" | "stages">;

const pausedStages = (work: Team) => LANE_STAGES.filter((stage) => work.stages.some((s) => s.name === stage && s.paused));

/** Why the whole team is not running, as one sentence, or null when any of it is. A silent controller is never reported as working. */
export function teamHalted(work: Team, now: number): string | null {
  if (work.pulse === "not-reporting") return "The team isn’t running.";
  if (work.pulse === "stopped") return "The team is stopped.";
  if (work.pulse === "usage-hold") return `On a usage hold, ${resumesIn(work.quota?.holdUntil, now)}.`;
  if (work.pulse === "paused") return "The team is paused.";
  return pausedStages(work).length === LANE_STAGES.length ? "The team is paused. Resume it in Settings." : null;
}

/** Why the team is not running normally, as one sentence, or null when it is: halted, or only some stages paused. */
export function teamTrouble(work: Team, now: number): string | null {
  const halted = teamHalted(work, now);
  if (halted) return halted;
  const paused = pausedStages(work);
  if (paused.length === 0) return null;
  const words = paused.map((stage) => STAGE_VERBS[stage]).join(", ");
  return `${words.charAt(0).toUpperCase()}${words.slice(1)} paused.`;
}
