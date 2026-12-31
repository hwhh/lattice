"use client";

import Link from "next/link";
import { ChevronRight } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { Markdown } from "@/components/ai-elements/markdown";
import { answerRun, AskAnswer, FollowupRow } from "@/components/ask/answer";
import { ChangeCard } from "@/components/ask/change-card";
import { Checklist } from "@/components/ask/checklist";
import { Composer } from "@/components/ask/composer";
import { EventLine } from "@/components/ask/event-line";
import { LiveLine } from "@/components/ask/live-line";
import { ParkAnswer } from "@/components/ask/park-answer";
import { Publish } from "@/components/ask/publish";
import { Tldr } from "@/components/ask/tldr";
import { TryAgain } from "@/components/ask/try-again";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { issueHref, WaitingCard } from "@/components/workspace/waiting-card";
import { useIssue, useLayoutWork, useRuns, useSession, useUpdateIssue, type IssueComment, type Trace } from "@/lib/api";
import type { TracePark } from "@/lib/api-types";
import { checklist, type Checklist as Card } from "@/lib/domain/checklist";
import { parkWord } from "@/lib/domain/story";
import { threadRows, type ThreadRow } from "@/lib/domain/thread";
import { teamHalted } from "@/lib/domain/work-view";
import { cn } from "@/lib/utils";

/** Where a row starts clear of the sticky header: `scroll-mt-20`. */
const TOP = 80;

const pastEnd = (thread: HTMLElement) => thread.getBoundingClientRect().bottom - window.innerHeight;
const toEnd = (thread: HTMLElement) => thread.scrollIntoView({ block: "end" });
const rowsOf = (thread: HTMLElement) => [...thread.querySelectorAll("[data-row]")];
/** The width the document's scrollbar takes, 0 while the page fits the window or where scrollbars float over it. */
const scrollbar = () => window.innerWidth - document.documentElement.clientWidth;
/** How much the conversation says, at any width: it changes with every row, reply and "Replying…". */
const saidIn = (thread: HTMLElement) => thread.querySelector("[role=log]")!.textContent.length;
/** The last row when it is the ask's result, its answer or its end. */
const resultIn = (thread: HTMLElement) => rowsOf(thread).at(-1)?.closest("[data-row=answer], [data-row=end]") ?? undefined;
/** Where the reader is: at this width and scrollbar, with this much said, how far the end is past the window's, and the rows they see. */
const placeOf = (thread: HTMLElement) => ({
  width: thread.clientWidth,
  bar: scrollbar(),
  said: saidIn(thread),
  result: resultIn(thread)?.getBoundingClientRect().height,
  past: pastEnd(thread),
  rows: rowsOf(thread).map((row) => ({ row, at: row.getBoundingClientRect() })).filter(({ at }) => at.bottom > TOP && at.top < window.innerHeight),
});
/** A place, and the one the reader last put themselves at (`chose`): while nothing more is said, another width is settled from that one, so that turning a phone and back returns to it. */
type Place = ReturnType<typeof placeOf> & { chose: ReturnType<typeof placeOf> };
const chosen = (place: ReturnType<typeof placeOf>): Place => ({ ...place, chose: place });

/** Puts the reader back at their place, or opens the conversation when they have none yet. A thread hidden behind a pane waits until it shows. `drew`: the result grew with no render. */
function settle(thread: HTMLElement, place: RefObject<Place | null>, ready: boolean, drew = false) {
  if (thread.clientWidth === 0) {
    if (place.current) place.current.width = 0; // so that showing it counts as a change of width
    return;
  }
  const was = place.current, chose = was?.chose.said === saidIn(thread) ? was.chose : undefined;
  if (was) {
    const { rows, past } = was.width === thread.clientWidth ? was : chose ?? was;
    // With the end in view it is what holds still; within 8 px of the window's it is kept there, so that rounded scroll positions never add up.
    // Else the rows do, by the smallest move: one may itself have moved to the end.
    const [moved] = past < 8 ? [pastEnd(thread) - (past > -8 ? 0 : past)] : rows.filter(({ row }) => row.isConnected).map(({ row, at }) => row.getBoundingClientRect().top - at.top).sort((a, b) => Math.abs(a) - Math.abs(b));
    if (moved) window.scrollBy(0, moved);
    // A result that lands under a reader at the thread's end (not below it, in a stacked panel) is read from its start, when it is too long to fit.
    // One they are acting in (its follow-up form opened) grows by their doing. Keeping the end may have moved its start by those 8 px: that is not past it.
    const result = resultIn(thread), before = was.rows.find(({ row }) => row === result);
    if (Math.abs(past) < 8 && (drew || was.said !== saidIn(thread)) && result && !result.contains(document.activeElement) && result.getBoundingClientRect().top < TOP && !(before && before.at.top < TOP - 8)) result.scrollIntoView({ block: "start" });
  } else if (ready) {
    // On a question waiting for the owner, else on the latest row: all of it, or its start when it is too long to fit.
    const target = thread.querySelector("[data-asks]") ?? rowsOf(thread).at(-1);
    target?.scrollIntoView({ block: "start" });
    // A row that fits would leave a gap, or on a stacked page the panel, under the message box.
    if (!target || pastEnd(thread) < 0) toEnd(thread);
  } else return;
  const now = placeOf(thread);
  place.current = chose && chose.width !== now.width ? { ...now, chose } : chosen(now);
}

/**
 * Keeps the reader's place: where the end of the conversation is while it is in view, else the rows they see. It is noted when they scroll or open a text
 * ("Show more"), and restored after every render and every change of width (a scroll in that same frame gives way to it). The browser's own scroll
 * anchoring cannot do that (Safari has none, Chrome anchors to the sidebar, which never moves), so the thread opts out of it. `follow` takes the reader to
 * the end, as answering does; `hold` keeps a line they click where it is while rows come or go around it; `sent` brings their message into view once it has
 * arrived, with what is under it, clear of the header.
 */
function useFollow(ref: RefObject<HTMLElement | null>, ready: boolean) {
  const place = useRef<Place | null>(null);
  const sending = useRef<string | null>(null);
  // The owner's message, once it is a row: it may show before or after the send resolves, which waits for every view to be read again.
  const reveal = () => {
    const thread = ref.current, row = thread && [...thread.querySelectorAll<HTMLElement>("[data-mine]")].find((message) => message.dataset.mine === sending.current);
    if (!thread || !row || thread.clientWidth === 0) return; // a thread behind a pane is not placed; it is, once it shows and renders
    sending.current = null;
    row.closest("[data-row]")!.scrollIntoView({ block: "start" });
    place.current = chosen(placeOf(thread));
  };
  useLayoutEffect(() => settle(ref.current!, place, ready));
  useLayoutEffect(() => { if (sending.current) reveal(); });
  // The thread's own opt-out only keeps its rows from being the browser's anchor; the page that scrolls it must opt out too, or a line that grows
  // below the reader's (an opened answer) is followed to the end by the browser itself.
  useEffect(() => {
    const page = document.documentElement;
    page.style.overflowAnchor = "none";
    return () => { page.style.overflowAnchor = ""; };
  }, []);
  useEffect(() => {
    const thread = ref.current!;
    const moved = () => {
      const was = place.current;
      // Their own doing: they scrolled, or opened a text, which may bring the scrollbar and with it a new width.
      const own = was && (thread.clientWidth === was.width || scrollbar() !== was.bar);
      // A result that grows with no render (a code block drawn late) under a reader at the end, or below it in a stacked panel, is not their doing either.
      const drew = !!own && was.past < 8 && resultIn(thread)?.getBoundingClientRect().height !== was.result;
      if (!own || drew || was.width === 0 || thread.clientWidth === 0) return settle(thread, place, ready, drew);
      // Nothing is elsewhere than noted: the scroll was the one that settled them there.
      if (pastEnd(thread) === was.past && was.rows.every(({ row, at }) => row.getBoundingClientRect().top === at.top)) return;
      place.current = chosen(placeOf(thread));
    };
    // The log is as tall as its rows, where the thread is stretched to the page and may keep its size.
    const resized = new ResizeObserver(moved);
    resized.observe(thread.querySelector("[role=log]")!);
    window.addEventListener("scroll", moved, { passive: true });
    return () => {
      resized.disconnect();
      window.removeEventListener("scroll", moved);
    };
  }, [ref, ready]);
  // A thread behind a pane shows again with no render of its own: its message, if one waits, is brought into view then.
  useEffect(() => {
    const shown = new ResizeObserver(() => { if (sending.current) reveal(); });
    shown.observe(ref.current!);
    return () => shown.disconnect();
  });
  return {
    follow: () => {
      if (!ref.current) return;
      toEnd(ref.current);
      place.current = chosen(placeOf(ref.current)); // a render before the scroll event would otherwise put them back
    },
    // Only this line is kept: with the end in view, the end would be, and an opened fold would carry the line away from it.
    hold: (line: Element) => {
      if (ref.current) place.current = chosen({ ...placeOf(ref.current), past: Infinity, rows: [{ row: line, at: line.getBoundingClientRect() }] });
    },
    sent: ({ id }: IssueComment) => {
      sending.current = id;
      reveal();
    },
  };
}

/** Text as written, never markup; a very long one opens on its first lines. */
function Words({ text, className }: { text: string; className?: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > 900 || text.split("\n").length > 12;
  return <div className={cn("min-w-0 [overflow-wrap:anywhere]", className)}>
    <p className={cn("whitespace-pre-wrap", long && !open && "line-clamp-8")}>{text}</p>
    {long && <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="mt-1 text-sm underline underline-offset-4">{open ? "Show less" : "Show more"}</button>}
  </div>;
}

/** Markdown written by an agent or PM; a very long one opens on its first block. */
function MarkdownNote({ text, className }: { text: string; className?: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > 900 || text.split("\n").length > 12;
  return <div className={cn("min-w-0 [overflow-wrap:anywhere]", className)}>
    <div className={cn(long && !open && "max-h-56 overflow-hidden")}>
      <Markdown className="text-[length:inherit] leading-[inherit]">{text}</Markdown>
    </div>
    {long && <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="mt-1 text-sm underline underline-offset-4">{open ? "Show less" : "Show more"}</button>}
  </div>;
}

const Bubble = ({ children }: { children: ReactNode }) => <div className="ml-auto w-fit max-w-[85%] rounded-[20px] bg-muted px-4 py-2.5">{children}</div>;

/** The owner's message, the reply to one with the change it made, or a quiet note from anyone else. `owed` stands under a message still owed its reply. */
function Message({ comment, owed, trace }: Pick<View, "owed" | "trace"> & { comment: IssueComment }) {
  const when = new Date(comment.createdAt).toLocaleString();
  if (comment.authorRole === "owner") return <div title={when} data-mine={comment.id}>
    <Bubble><p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{comment.body}</p></Bubble>
    {comment.replyOwed && owed && <p role="status" className="mt-1.5 text-right text-[13px] text-muted-foreground">{owed}</p>}
  </div>;
  if (comment.replyTo || comment.followup) return <div title={when}>
    <Markdown className="[&>p]:max-w-[60ch]">{comment.body}</Markdown>
    {comment.followup && <FollowupRow newRef={comment.followup} />}
    {comment.change && <ChangeCard change={comment.change} title={trace.leaves.find((leaf) => leaf.identifier === comment.change!.part)?.title} />}
  </div>;
  return <div title={when} className="text-sm text-muted-foreground">
    <span className="font-medium">{comment.authorRole === "pm" ? "PM" : <span className="capitalize">{comment.authorRole}</span>}</span>
    <MarkdownNote text={comment.body} className="[&_p]:max-w-[68ch]" />
  </div>;
}

type Given = { q: string; answer: string }[];

/** One line that opens to what is under it: a button, so it is reached by keyboard and says whether it is open. */
function FoldLine({ label, open, onToggle }: { label: string; open: boolean; onToggle: (line: HTMLButtonElement) => void }) {
  return <button type="button" aria-expanded={open} onClick={(event) => onToggle(event.currentTarget)} className="group flex min-h-8 max-w-full items-center gap-2 text-[15px] text-muted-foreground hover:text-foreground">
    <span className="min-w-0 truncate">{label}</span>
    <ChevronRight aria-hidden className="size-3.5 shrink-0 transition-transform group-aria-expanded:rotate-90" />
  </button>;
}

/** What the owner chose, or Lattice decided, as one line: the answer itself when it is one short one. */
const answeredLabel = (items: Given, by: "You" | "Lattice") => {
  if (items.length === 1 && items[0].answer.length <= 40) return `${by} chose ${items[0].answer}`;
  return `${by === "You" ? "You answered" : "Lattice decided"} ${items.length} ${items.length === 1 ? "question" : "questions"}`;
};

/** An answered question is one line until it is opened. */
function Answered({ items, by }: { items: Given; by: "You" | "Lattice" }) {
  const [open, setOpen] = useState(false);
  return <div className="flex flex-col gap-3">
    <FoldLine label={answeredLabel(items, by)} open={open} onToggle={() => setOpen(!open)} />
    {open && <AnsweredCard items={items} by={by === "You" ? "You answered" : "Lattice decided"} />}
  </div>;
}

function AnsweredCard({ items, by }: { items: Given; by: string }) {
  return <section aria-label="Answered" className="flex flex-col gap-3 rounded-[20px] bg-muted/40 px-5 py-4">
    <p className="text-[13px] font-medium text-muted-foreground">{by}</p>
    <dl className="flex flex-col gap-3">
      {items.map(({ q, answer }, index) => <div key={index} className="flex flex-col gap-0.5">
        <dt className="text-sm text-muted-foreground"><MarkdownNote text={q} /></dt>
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

type View = { trace: Trace; stale: boolean; owner: boolean; report: (notice: string | null) => void; follow: () => void; owed: string | null; card: Card | null; fold: { open: boolean; toggle: (line: HTMLButtonElement) => void } };

/** One open park, answered here against its own issue and claim. Once answered it shows the answer, until the trace carries it as a decision. */
function Question({ park, trace, stale, owner, report, follow }: View & { park: TracePark }) {
  const [given, setGiven] = useState<{ index: number; answer: string }[] | null>(null);
  if (given) return <Answered by="You" items={park.questions.map(({ q }, index) => ({ q, answer: given.find((answer) => answer.index === index)?.answer ?? "" }))} />;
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
    case "message": return <Message comment={row.comment} {...view} />;
    case "question": return <Question park={row.park} {...view} />;
    case "answered": return <Answered items={row.decision.items} by={row.decision.answeredBy === "owner" ? "You" : "Lattice"} />;
    case "answer": return <AskAnswer trace={trace} owner={view.owner} started={row.started} />;
    case "checklist": return view.card && <Checklist card={view.card} />;
    case "fold": return <FoldLine label={row.label} open={view.fold.open} onToggle={view.fold.toggle} />;
    case "end": return <Tldr trace={trace} />;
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
  // With no data yet every poll resets the query to pending, so an earlier failure is known from its count.
  const failed = detail.isError || (!detail.data && (detail.failureCount > 0 || detail.errorUpdateCount > 0));
  // Read here, not under each message: a line that came without a render of the thread would push the end out of view.
  const work = useLayoutWork();
  const halted = work.data ? teamHalted(work.data, work.dataUpdatedAt) : null;
  const owed = work.data ? halted ?? "Replying…" : null;
  const card = checklist(trace);
  // A done ask opens folded, but one that finishes while it is read keeps its rows where they are: the fold is a line before them, never a parent of them.
  const [folded, setFolded] = useState(() => trace.issue.status === "done");
  if (folded && trace.issue.status !== "done") setFolded(false); // reopened: it may finish again under the reader
  const rows = detail.data || failed ? threadRows(trace, detail.data?.comments ?? [], !!card) : null;
  const triage = owner && trace.issue.status === "backlog" && !trace.parks.some((park) => park.identifier === trace.issue.identifier);
  // A finished question's answer is a request of its own: the page takes its place once the answer has its full length.
  const runs = useRuns(answerRun(trace) ? trace.issue.identifier : null);
  const loading = !!answerRun(trace) && !runs.data && !runs.isError && runs.failureCount === 0;
  const { follow, hold, sent } = useFollow(thread, !!rows && !loading);

  return <section ref={thread} aria-label="Conversation" className="flex flex-1 flex-col [overflow-anchor:none]">
    <div role="log" className="flex flex-col pb-8">
      {trace.words && <Bubble><Words text={trace.words} /></Bubble>}
      {!rows && <Skeleton aria-label="Loading" className="mt-6 h-16" />}
      {rows?.filter((row) => !(folded && row.folded)).map((row, index, shown) => <div key={row.key} data-row={row.kind} className={cn("min-w-0 scroll-mt-20", row.kind === "event" && shown[index - 1]?.kind === "event" ? "mt-0.5" : "mt-6")}>
        <Row row={row} trace={trace} stale={stale} owner={owner} report={setNotice} follow={follow} owed={owed} card={card} fold={{ open: !folded, toggle: (line) => { hold(line); setFolded(!folded); } }} />
      </div>)}
      {rows && trace.publish && <div className="mt-6"><Publish issueRef={trace.issue.identifier} card={trace.publish} owner={owner} /></div>}
      {triage && <div className="mt-6"><BacklogTriage trace={trace} /></div>}
    </div>
    <div className="sticky bottom-0 mt-auto flex flex-col gap-2 bg-background pt-3 pb-4">
      {failed && <p role="alert" className="px-2 text-sm text-destructive">Couldn’t load the messages.</p>}
      {notice && <p role="alert" className="px-2 text-sm text-destructive [overflow-wrap:anywhere]">{notice}</p>}
      <LiveLine trace={trace} owner={owner} halted={halted} />
      {trace.ask ? <Link href={issueHref(trace.ask.identifier)} className="w-fit text-sm font-medium underline underline-offset-4 [overflow-wrap:anywhere]">
        Back to the conversation · {trace.ask.title}
      </Link> : owner && (trace.issue.status === "canceled" ? <TryAgain issueId={trace.issue.id} issueRef={trace.issue.identifier} /> : <Composer issueId={trace.issue.id} issueRef={trace.issue.identifier} onSent={sent} />)}
    </div>
  </section>;
}
