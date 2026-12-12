"use client";

import Link from "next/link";
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { answerRun, AskAnswer } from "@/components/ask/answer";
import { Composer } from "@/components/ask/composer";
import { EventLine } from "@/components/ask/event-line";
import { ParkAnswer } from "@/components/ask/park-answer";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { StationGlyph } from "@/components/workspace/route";
import { WaitingCard } from "@/components/workspace/waiting-card";
import { useIssue, useLayoutWork, useRuns, useSession, useUpdateIssue, type IssueComment, type Trace } from "@/lib/api";
import type { TracePark } from "@/lib/api-types";
import { partView, runHref } from "@/lib/domain/route";
import { askStatus, firstSentence, outcome, parkWord } from "@/lib/domain/story";
import { threadRows, type ThreadRow } from "@/lib/domain/thread";
import { teamHalted } from "@/lib/domain/work-view";
import { cn } from "@/lib/utils";

/** How close to the end, in pixels, a reader counts as following along. */
const NEAR = 120;
/** Where a row starts clear of the sticky header: `scroll-mt-20`. */
const TOP = 80;

const atEnd = (thread: HTMLElement) => Math.abs(thread.getBoundingClientRect().bottom - window.innerHeight) < NEAR;
const toEnd = (thread: HTMLElement) => thread.scrollIntoView({ block: "end" });
const rowsOf = (thread: HTMLElement) => [...thread.querySelectorAll("[data-row]")];
const inView = (thread: HTMLElement) => rowsOf(thread).map((row) => ({ row, at: row.getBoundingClientRect() })).filter(({ at }) => at.bottom > TOP && at.top < window.innerHeight);

/**
 * Where the page stands as the conversation opens and changes. It opens on a question waiting for the owner, else on the latest row: all of it, or its
 * start when it is too long to fit. Then a reader at the end follows new rows, and for anyone else the rows in view stay where they are on screen.
 * The browser's own scroll anchoring cannot do that (Safari has none, Chrome anchors to the sidebar, which never moves), so the thread opts out of it.
 * The returned function takes the reader to the end: what they send or answer brings them along.
 */
function useFollow(thread: RefObject<HTMLElement | null>, latest: string | null) {
  const near = useRef(true);
  const last = useRef<string | null>(null);
  const seen = useRef<ReturnType<typeof inView>>([]);
  useEffect(() => {
    const track = () => {
      near.current = atEnd(thread.current!);
      seen.current = inView(thread.current!);
    };
    window.addEventListener("scroll", track, { passive: true });
    // What grows or rewraps on its own ("Show more", a pane opening) is where the reader now is, not a move to undo at the next poll.
    // The log is as tall as its rows, where the thread is stretched to the page and may keep its size.
    const resized = new ResizeObserver(track);
    resized.observe(thread.current!.querySelector("[role=log]")!);
    return () => {
      window.removeEventListener("scroll", track);
      resized.disconnect();
    };
  }, [thread]);
  useLayoutEffect(() => {
    if (latest === null) return;
    const page = thread.current!;
    if (last.current === null) {
      const target = page.querySelector("[data-asks]") ?? rowsOf(page).at(-1);
      target?.scrollIntoView({ block: "start" });
      // A row that fits would leave a gap, or on a stacked page the panel, under the message box.
      if (!target || page.getBoundingClientRect().bottom < window.innerHeight) toEnd(page);
      near.current = atEnd(page);
    } else if (near.current && latest !== last.current) {
      toEnd(page);
    } else {
      // The smallest move, because a row in view may itself have moved to the end.
      const [moved] = seen.current.filter(({ row }) => row.isConnected).map(({ row, at }) => row.getBoundingClientRect().top - at.top).sort((a, b) => Math.abs(a) - Math.abs(b));
      if (moved) window.scrollBy(0, moved);
    }
    last.current = latest;
    seen.current = inView(page);
  });
  return () => {
    near.current = true; // the new row may render only after this
    if (!thread.current) return;
    toEnd(thread.current);
    seen.current = inView(thread.current); // a render before the scroll event would otherwise put them back
  };
}

/** Text as written, never markup; a very long one opens on its first lines. */
function Words({ text, className }: { text: string; className?: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > 900 || text.split("\n").length > 12;
  return <div className={cn("min-w-0 [overflow-wrap:anywhere]", className)}>
    <p className={cn("whitespace-pre-wrap", long && !open && "line-clamp-8")}>{text}</p>
    {long && <button type="button" onClick={() => setOpen(!open)} className="mt-1 text-sm underline underline-offset-4">{open ? "Show less" : "Show more"}</button>}
  </div>;
}

const Bubble = ({ children }: { children: ReactNode }) => <div className="ml-auto w-fit max-w-[85%] rounded-[20px] bg-muted px-4 py-2.5">{children}</div>;

/** Under a message still owed its reply: that one is coming, or why the team is not there to write it. */
function Owed() {
  const work = useLayoutWork();
  if (!work.data) return null;
  return <p role="status" className="mt-1.5 text-right text-[13px] text-muted-foreground">{teamHalted(work.data, work.dataUpdatedAt) ?? "Replying…"}</p>;
}

/** The owner's message, the reply to one, or a quiet note from anyone else. */
function Message({ comment }: { comment: IssueComment }) {
  const when = new Date(comment.createdAt).toLocaleString();
  if (comment.authorRole === "owner") return <div title={when}>
    <Bubble><p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{comment.body}</p></Bubble>
    {comment.replyOwed && <Owed />}
  </div>;
  if (comment.replyTo) return <p title={when} className="max-w-[60ch] whitespace-pre-wrap [overflow-wrap:anywhere]">{comment.body}</p>;
  return <div title={when} className="max-w-[68ch] text-sm text-muted-foreground">
    <span className="font-medium">{comment.authorRole === "pm" ? "PM" : <span className="capitalize">{comment.authorRole}</span>}</span>
    <Words text={comment.body} />
  </div>;
}

function Answered({ items, by }: { items: { q: string; answer: string }[]; by: string }) {
  return <section aria-label="Answered" className="flex flex-col gap-3 rounded-[20px] bg-muted/40 px-5 py-4">
    <p className="text-[13px] font-medium text-muted-foreground">{by}</p>
    <dl className="flex flex-col gap-3">
      {items.map(({ q, answer }, index) => <div key={index} className="flex flex-col gap-0.5">
        <dt className="text-sm text-muted-foreground"><Words text={q} /></dt>
        <dd className="whitespace-pre-wrap [overflow-wrap:anywhere]">{answer}</dd>
      </div>)}
    </dl>
  </section>;
}

/** A park that clears by itself has its cause as the headline and offers no action beyond a send-back's Retry. */
function parkCard(park: TracePark) {
  const word = parkWord(park);
  if (word === "Waiting") return { passive: true, label: "Waiting · clears by itself" };
  return { label: word === "Needs you" ? "Waiting for you" : word };
}

type View = { trace: Trace; stale: boolean; owner: boolean; report: (notice: string | null) => void; follow: () => void };

/** One open park, answered here against its own issue and claim. Once answered it shows the answer, until the trace carries it as a decision. */
function Question({ park, trace, stale, owner, report, follow }: View & { park: TracePark }) {
  const [given, setGiven] = useState<{ index: number; answer: string }[] | null>(null);
  if (given) return <Answered by="You answered" items={park.questions.map(({ q }, index) => ({ q, answer: given.find((answer) => answer.index === index)?.answer ?? "" }))} />;
  const card = parkCard(park);
  const running = !stale && trace.liveness === "live" && trace.leaves.some((leaf) => leaf.state === "running");
  return <div className="scroll-mt-20" data-asks={park.questions.length > 0 && !card.passive ? "" : undefined}>
    <WaitingCard park={park} part={park.identifier === trace.issue.identifier ? undefined : park.title} {...card} running={running} report={report}>
      {owner && park.questions.length > 0 && !card.passive && <ParkAnswer park={park} stale={stale} onAnswered={(answers) => { setGiven(answers); follow(); }} />}
    </WaitingCard>
  </div>;
}

/** An ask still in the backlog waits for someone to pick it up; the owner can do that here. */
function BacklogTriage({ trace }: { trace: Trace }) {
  const promote = useUpdateIssue();
  const cancel = useUpdateIssue();
  return <section aria-label="Backlog triage" className="flex flex-col items-start gap-3">
    <p>This is saved for later. Start it now?</p>
    <div className="flex gap-2">
      <Button size="lg" className="px-4" disabled={promote.isPending} onClick={() => promote.mutate({ ref: trace.issue.id, status: "todo" })}>Queue work</Button>
      <Button size="lg" className="px-4" variant="outline" disabled={cancel.isPending} onClick={() => cancel.mutate({ ref: trace.issue.id, status: "canceled" })}>Close</Button>
    </div>
  </section>;
}

function Row({ row, ...view }: View & { row: ThreadRow }) {
  const { trace } = view;
  const page = trace.issue.identifier;
  switch (row.kind) {
    case "message": return <Message comment={row.comment} />;
    case "question": return <Question park={row.park} {...view} />;
    case "answered": return <Answered items={row.decision.items} by={row.decision.answeredBy === "owner" ? "You answered" : "Lattice decided"} />;
    case "answer": return <AskAnswer trace={trace} owner={view.owner} />;
    case "plan": {
      const parts = row.event.parts.length;
      return <p className="[overflow-wrap:anywhere]">
        {row.event.said ? firstSentence(outcome(row.event.said)) : parts > 1 ? `I split this into ${parts} parts.` : "I planned this as one piece of work."}{" "}
        <Link href={runHref(page, page, row.event.runId)} scroll={false} className="text-sm text-muted-foreground underline underline-offset-4">See the plan</Link>
      </p>;
    }
    case "end": return <Words text={trace.said ? outcome(trace.said) : "All done."} />;
    case "event": return <EventLine event={row.event} page={page} live={trace.liveness === "live"} />;
  }
}

/** The ask as one conversation, with how it stands now and the message box pinned under it. */
export function Thread({ trace, stale }: { trace: Trace; stale: boolean }) {
  const detail = useIssue(trace.issue.identifier);
  // Every write here is the owner's: a member, or a session not yet known, only reads.
  const owner = useSession(true).data?.role === "owner";
  const [notice, setNotice] = useState<string | null>(null);
  const thread = useRef<HTMLElement>(null);
  // Comments come from a second request; the rows wait for its first answer, so they do not jump as it lands.
  const failed = !detail.data && (detail.isError || detail.failureCount > 0);
  const rows = detail.data || failed ? threadRows(trace, detail.data?.comments ?? []) : null;
  const triage = owner && trace.issue.status === "backlog" && !trace.parks.some((park) => park.identifier === trace.issue.identifier);
  // A finished question's answer is a request of its own: the page takes its place once the answer has its full length.
  const runs = useRuns(answerRun(trace) ? trace.issue.identifier : null);
  const loading = !!answerRun(trace) && !runs.data && !runs.isError && runs.failureCount === 0;
  const follow = useFollow(thread, rows && !loading ? `${rows.length} ${rows.at(-1)?.key}` : null);

  return <section ref={thread} aria-label="Conversation" className="flex flex-1 flex-col [overflow-anchor:none]">
    <div role="log" className="flex flex-col pb-8">
      {trace.words && <Bubble><Words text={trace.words} /></Bubble>}
      {!rows && <Skeleton aria-label="Loading" className="mt-6 h-16" />}
      {rows?.map((row, index) => <div key={row.key} data-row={row.kind} className={cn("min-w-0 scroll-mt-20", row.kind === "event" && rows[index - 1]?.kind === "event" ? "mt-0.5" : "mt-6")}>
        <Row row={row} trace={trace} stale={stale} owner={owner} report={setNotice} follow={follow} />
      </div>)}
      {failed && <p role="alert" className="mt-6 text-sm text-destructive">Couldn’t load the messages.</p>}
      {triage && <div className="mt-6"><BacklogTriage trace={trace} /></div>}
    </div>
    <div className="sticky bottom-0 mt-auto flex flex-col gap-2 bg-background pt-3 pb-4">
      {notice && <p role="alert" className="px-2 text-sm text-destructive [overflow-wrap:anywhere]">{notice}</p>}
      <p role="status" aria-label="Now" className="flex items-start gap-2.5 px-2 text-[13px] text-muted-foreground [overflow-wrap:anywhere]">
        <StationGlyph state={partView(trace, trace.leaf, trace.liveness === "live", (id) => id).glyph} className="mt-1 size-3" />
        {askStatus(trace)}
      </p>
      {owner && <Composer issueRef={trace.issue.identifier} onSent={follow} />}
    </div>
  </section>;
}
