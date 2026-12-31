import type { IssueComment, Trace, TracePark } from "@/lib/api-types";
import { isPlanning } from "./route";
import { formatDuration } from "./runs";
import { parkWord, type StoryEvent } from "./story";

export type TraceDecision = Trace["decisions"][number];

/** One row of an ask's conversation, after the request itself. `at` is an ISO time; `folded` is a row that a done ask's fold hides. */
export type ThreadRow = { key: string; at: string; folded?: boolean } & (
  | { kind: "checklist" }
  /** A done ask's line over everything between its request and its result. */
  | { kind: "fold"; label: string }
  | { kind: "event"; event: StoryEvent }
  /** A question ask's latest answer; the answer itself is read from the run history. */
  | { kind: "answer"; started?: string }
  /** The ask itself is done. */
  | { kind: "end" }
  | { kind: "question"; park: TracePark }
  | { kind: "answered"; decision: TraceDecision }
  | { kind: "message"; comment: IssueComment }
);

/** The run an event is about; an attempt's is its first build, so its row keeps its key as the attempt goes on. */
const runOf = (event: StoryEvent) => ("runId" in event ? event.runId : event.kind === "attempt" ? event.built.runId : undefined);

const answered = (event: StoryEvent) => (event.kind === "answered" || event.kind === "scoped") && event.by !== null;

function eventRow(event: StoryEvent, answer: StoryEvent | undefined, started?: string): ThreadRow {
  const row = { key: `${event.kind}:${runOf(event) ?? event.part?.identifier ?? "ask"}`, at: event.at };
  if (event === answer) return { ...row, kind: "answer", started };
  if (event.kind === "done" && !event.part) return { ...row, kind: "end" };
  return { ...row, kind: "event", event };
}

/** What a checklist row already shows: attempts, merges, a part's plan and finish, the ask's newest plan and any live check that did not fail. */
const shown = (event: StoryEvent, plan: StoryEvent | undefined) =>
  event.kind === "attempt" || event.kind === "merged" || event === plan || (!!event.part && (event.kind === "planned" || event.kind === "done")) || (event.kind === "live-check" && event.outcome !== "failed");

/** Consecutive waits of the ask, or of one part, as one row on the latest of them; the row keeps the first one's key. */
function foldWaits(rows: readonly ThreadRow[]): ThreadRow[] {
  const folded: ThreadRow[] = [];
  for (const row of rows) {
    const last = folded.at(-1);
    if (row.kind === "event" && row.event.kind === "waiting" && last?.kind === "event" && last.event.kind === "waiting" && last.event.part?.identifier === row.event.part?.identifier) {
      const whys = [...new Set([...(last.event.whys ?? [last.event.why]), row.event.why])];
      folded[folded.length - 1] = { ...last, event: { ...row.event, whys, count: (last.event.count ?? 1) + 1 } };
    } else folded.push(row);
  }
  return folded;
}

const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** A done ask's one line: the time its runs took (the parts' too), its parts and the answers the owner gave. */
function foldLabel({ effort, children, decisions }: Pick<Trace, "effort" | "children" | "decisions">): string {
  const parts = children.filter((part) => !part.canceled).length;
  const answers = decisions.filter((decision) => decision.answeredBy === "owner").flatMap((decision) => decision.items).length;
  return [effort.runMs > 0 && `${formatDuration(effort.runMs)} of work`, parts > 0 && count(parts, "part", "parts"), answers > 0 && `${count(answers, "answer", "answers")} from you`]
    .filter(Boolean).join(" · ") || "What came before";
}

/**
 * Everything that happened on an ask in one time order; rows of the same moment keep the order event, answered question, open question, comment.
 * Each question has one row: an answered park's story event gives way to its decision, an open park's to the card that answers it.
 * With a checklist (`card`), it comes last before the result and the events it shows go (while the ask is planned again it shows only "Plan", so they stay); the parks the owner can act on come after it, so the last row is what waits for them; one that clears by itself keeps its time.
 * Waits with nothing shown between them are one row.
 * A done ask folds everything before its result under one line.
 */
export function threadRows(trace: Pick<Trace, "story" | "decisions" | "parks" | "now" | "issue" | "effort" | "children" | "leaf">, comments: readonly IssueComment[], card: boolean): ThreadRow[] {
  const { story, decisions, parks, now } = trace;
  const hides = card && !isPlanning(trace);
  const open = new Set(parks.map((park) => park.claimId));
  const asked = (claimId: string) => story.find((event) => runOf(event) === claimId)?.at;
  const answer = story.findLast((event) => event.kind === "answered-question" && !event.part);
  const plan = story.findLast((event) => event.kind === "planned" && !event.part);
  // A question ask ends with its answer, so being done as well says nothing new.
  const events = story.filter((event) => !answered(event) && !open.has(runOf(event) ?? "") && !(answer && event.kind === "done" && !event.part) && !(hides && shown(event, plan)));
  const parked = parks.map((park) => ({ acts: parkWord(park) !== "Waiting", row: { key: `question:${park.claimId}`, at: asked(park.claimId) ?? now, kind: "question", park } satisfies ThreadRow }));
  // A direct recommendation records its link on the answer card. Chat and retry links stay with their messages.
  const recommendation = answer && comments.findLast((comment) => comment.followup && comment.author === "recommendation");
  const rows = foldWaits([
    ...events.map((event) => eventRow(event, answer, recommendation?.followup ?? undefined)),
    ...decisions.map((decision): ThreadRow => ({ key: `answered:${decision.identifier}:${decision.stage}:${decision.answeredAt}`, at: decision.answeredAt, kind: "answered", decision })),
    ...parked.filter(({ acts }) => !acts).map(({ row }) => row),
    ...comments.filter((comment) => comment !== recommendation).map((comment): ThreadRow => ({ key: `message:${comment.id}`, at: comment.createdAt, kind: "message", comment })),
  ].sort((a, b) => Date.parse(a.at) - Date.parse(b.at)));
  const questions = parked.filter(({ acts }) => acts).map(({ row }) => row).sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
  const result = rows.findIndex((row) => row.kind === "end" || row.kind === "answer");
  const before = result < 0 ? rows : rows.slice(0, result);
  const inside: ThreadRow[] = card ? [...before, { key: "checklist", at: now, kind: "checklist" }] : before;
  const fold = trace.issue.status === "done" && result >= 0 && inside.length > 0;
  return [
    ...(fold ? [{ key: "fold", at: now, kind: "fold" as const, label: foldLabel(trace) }, ...inside.map((row) => ({ ...row, folded: true }))] : inside),
    ...(result < 0 ? [] : rows.slice(result)),
    ...questions,
  ];
}
