import type { IssueComment, Trace, TracePark } from "@/lib/api-types";
import type { StoryEvent } from "./story";

export type TraceDecision = Trace["decisions"][number];

/** One row of an ask's conversation, after the request itself. `at` is an ISO time. */
export type ThreadRow = { key: string; at: string } & (
  | { kind: "plan"; event: Extract<StoryEvent, { kind: "planned" }> }
  | { kind: "event"; event: StoryEvent }
  /** A question ask's latest answer; the answer itself is read from the run history. */
  | { kind: "answer" }
  /** The ask itself is done. */
  | { kind: "end" }
  | { kind: "question"; park: TracePark }
  | { kind: "answered"; decision: TraceDecision }
  | { kind: "message"; comment: IssueComment }
);

/** The run an event is about; an attempt's is its first build, so its row keeps its key as the attempt goes on. */
const runOf = (event: StoryEvent) => ("runId" in event ? event.runId : event.kind === "attempt" ? event.built.runId : undefined);

const answered = (event: StoryEvent) => (event.kind === "answered" || event.kind === "scoped") && event.by !== null;

function eventRow(event: StoryEvent, answer: StoryEvent | undefined): ThreadRow {
  const row = { key: `${event.kind}:${runOf(event) ?? event.part?.identifier ?? "ask"}`, at: event.at };
  if (event === answer) return { ...row, kind: "answer" };
  if (event.kind === "done" && !event.part) return { ...row, kind: "end" };
  return event.kind === "planned" && !event.part ? { ...row, kind: "plan", event } : { ...row, kind: "event", event };
}

/**
 * Everything that happened on an ask in one time order; rows of the same moment keep the order event, answered question, open question, comment.
 * Each question has one row: an answered park's story event gives way to its decision (which keeps every question whole and unfolded),
 * an open park's to the card that answers it.
 */
export function threadRows({ story, decisions, parks, now }: Pick<Trace, "story" | "decisions" | "parks" | "now">, comments: readonly IssueComment[]): ThreadRow[] {
  const open = new Set(parks.map((park) => park.claimId));
  const asked = (claimId: string) => story.find((event) => runOf(event) === claimId)?.at;
  const answer = story.findLast((event) => event.kind === "answered-question" && !event.part);
  // A question ask ends with its answer, so being done as well says nothing new.
  const events = story.filter((event) => !answered(event) && !open.has(runOf(event) ?? "") && !(answer && event.kind === "done" && !event.part));
  const rows: ThreadRow[] = [
    ...events.map((event) => eventRow(event, answer)),
    ...decisions.map((decision): ThreadRow => ({ key: `answered:${decision.identifier}:${decision.stage}:${decision.answeredAt}`, at: decision.answeredAt, kind: "answered", decision })),
    ...parks.map((park): ThreadRow => ({ key: `question:${park.claimId}`, at: asked(park.claimId) ?? now, kind: "question", park })),
    ...comments.map((comment): ThreadRow => ({ key: `message:${comment.id}`, at: comment.createdAt, kind: "message", comment })),
  ];
  return rows.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
}
