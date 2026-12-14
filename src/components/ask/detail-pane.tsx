"use client";

import { Maximize2, Minimize2, X } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode, type RefObject } from "react";
import { EvidenceTab } from "@/components/ask/evidence-tab";
import { Progress } from "@/components/ask/progress";
import { CLAIM, SPAN, SessionView } from "@/components/session/session-view";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { issueHref } from "@/components/workspace/waiting-card";
import { ApiError, useTrace, type Trace } from "@/lib/api";
import { runHref } from "@/lib/domain/route";
import { isIssueRef } from "@/lib/domain/work-view";
import { firstSentence } from "@/lib/domain/story";
import { store, useStored } from "@/lib/stored";
import { useSetSearchParams } from "@/lib/use-search-param";
import { cn } from "@/lib/utils";

const CLOSED = { part: null, run: null, of: null, session: null };
const WIDTH = "lattice.detail-pane-width";
const DEFAULT = 560;
const MIN = 400;
const ROOM = 420; // the least width the page beside the pane keeps
const STEP = 16;
const HEADING = "text-xl leading-tight font-semibold tracking-[-0.02em] [overflow-wrap:anywhere]";

/** The pane's width in pixels: the stored one, else the default. The layout caps it to leave the page its room. */
function usePaneWidth() {
  const stored = Number(useStored(WIDTH));
  return Number.isFinite(stored) && stored > 0 ? Math.max(MIN, Math.round(stored)) : DEFAULT;
}

/** Whether the row has room to dock the pane beside the page; a narrower row (a phone, a wide sidebar) gives the pane all of it. */
function useRoomToDock(row: RefObject<HTMLDivElement | null>) {
  const [room, setRoom] = useState(false);
  // Measured before paint, so a pane open on load never flashes in the wrong layout.
  useLayoutEffect(() => {
    const node = row.current!;
    // The document's scrollbar counts as room: docking makes the page tall enough to show it, and filling hides it again, so
    // judging the row without it would flip between the two every frame. Its coming and going resizes the row, which re-measures.
    const scrollbar = () => window.innerWidth - document.documentElement.clientWidth;
    const measure = () => setRoom(node.clientWidth + scrollbar() >= MIN + ROOM);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [row]);
  return room;
}

/**
 * The ask page with its right-hand pane docked beside it: `?part=REF` opens a part, `?run=CLAIM[&of=REF][&session=ID]` an agent
 * run. The address bar is its only state for what is open; width and expand are view state. The page stays mounted throughout,
 * so a half-written reply survives opening, expanding and closing the pane.
 */
export function DetailPane({ page, children }: { page: string; children: ReactNode }) {
  const params = useSearchParams();
  const part = params.get("part");
  const run = params.get("run");
  const open = part !== null || run !== null;
  const [expanded, setExpanded] = useState(false);
  // However it closed (Close, Back), the pane reopens beside the page.
  if (!open && expanded) setExpanded(false);
  const row = useRef<HTMLDivElement>(null);
  const docked = useRoomToDock(row);
  return <div ref={row} className="flex min-h-svh">
    <div className={cn("flex min-w-0 flex-1 flex-col", open && (expanded || !docked) && "hidden")}>{children}</div>
    {open && <OpenPane page={page} part={part} run={run} owner={params.get("of") ?? page} sessionId={params.get("session") ?? undefined}
      docked={docked} expanded={expanded} onExpand={() => setExpanded(!expanded)} row={row} />}
  </div>;
}

type Open = { page: string; part: string | null; run: string | null; owner: string; sessionId?: string };

type Layout = { docked: boolean; expanded: boolean; onExpand: () => void; row: RefObject<HTMLDivElement | null> };

function OpenPane({ page, part, run, owner, sessionId, docked, expanded, onExpand, row }: Open & Layout) {
  const setParams = useSetSearchParams();
  const width = usePaneWidth();
  const pane = useRef<HTMLElement>(null);
  // Focus moves into the pane when it opens, and back to whatever opened it when it closes.
  useEffect(() => {
    const opener = document.activeElement;
    pane.current?.focus();
    return () => { if (opener instanceof HTMLElement) opener.focus(); };
  }, []);
  const opened = useTrace(run === null && isIssueRef(part!) ? part : null);
  const title = run !== null ? "Agent session" : opened.data?.issue.title ?? "Part";
  const beside = docked && !expanded;
  return <aside ref={pane} tabIndex={-1} aria-label={title} style={beside ? { width: `min(${width}px, 100% - ${ROOM}px)` } : undefined}
    className={cn("sticky top-0 flex h-svh shrink-0 flex-col bg-background outline-none", beside ? "border-l" : "w-full flex-1")}>
    {beside && <PaneResizer width={width} row={row} />}
    <div className="workspace-topbar flex min-h-[45px] shrink-0 items-center gap-1 border-b px-3 py-1.5 sm:pl-[17px]">
      <span className="min-w-0 flex-1 truncate text-xs font-medium">{title}</span>
      {docked && <Button variant="ghost" size="icon-sm" className="text-muted-foreground" aria-label={expanded ? "Restore" : "Expand"} onClick={onExpand}>
        {expanded ? <Minimize2 /> : <Maximize2 />}
      </Button>}
      <Button variant="ghost" size="icon-sm" className="text-muted-foreground" aria-label="Close" onClick={() => setParams(CLOSED)}><X /></Button>
    </div>
    <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      {run !== null
        ? <RunBody page={page} claim={run} owner={owner} sessionId={sessionId} />
        : <PartBody page={page} identifier={part!} />}
    </div>
  </aside>;
}

/** A handle on the pane's left edge: drag or use the arrow keys to resize, double-click to reset. Only while docked. */
function PaneResizer({ width, row }: { width: number; row: RefObject<HTMLDivElement | null> }) {
  const resize = (next: number) => {
    const room = (row.current?.clientWidth ?? Infinity) - ROOM;
    store(WIDTH, String(Math.round(Math.max(MIN, Math.min(room, next)))));
  };
  const start = (event: PointerEvent<HTMLDivElement>) => {
    // A right-click's context menu can swallow the release, which would leave the drag running.
    if (event.button !== 0) return;
    // No text selection while dragging; the handle still takes focus for the arrow keys.
    event.preventDefault();
    event.currentTarget.focus();
    event.currentTarget.setPointerCapture(event.pointerId);
  };
  const move = (event: PointerEvent<HTMLDivElement>) => {
    // The pane sits on the row's right edge, so its width is the distance from the pointer to that edge.
    if (event.currentTarget.hasPointerCapture(event.pointerId) && row.current) resize(row.current.getBoundingClientRect().right - event.clientX);
  };
  const keys = (event: KeyboardEvent) => {
    const step = { ArrowLeft: STEP, ArrowRight: -STEP }[event.key];
    if (!step) return;
    event.preventDefault();
    resize(width + step);
  };
  return <div
    role="separator"
    aria-orientation="vertical"
    aria-label="Resize pane"
    aria-valuenow={width}
    aria-valuemin={MIN}
    tabIndex={0}
    onPointerDown={start}
    onPointerMove={move}
    onDoubleClick={() => resize(DEFAULT)}
    onKeyDown={keys}
    className="absolute inset-y-0 left-0 z-10 w-2 -translate-x-1/2 cursor-col-resize touch-none outline-none after:absolute after:inset-y-0 after:left-1/2 after:w-px after:-translate-x-1/2 after:transition-colors hover:after:w-0.5 hover:after:bg-foreground/20 focus-visible:after:bg-ring"
  />;
}

function Gone({ title }: { title: string }) {
  return <h2 className="p-5 text-xl font-semibold">{title}</h2>;
}

/** The pane's body while an ask's trace loads, fails or is missing. */
function Loaded({ identifier, what, children }: { identifier: string; what: "part" | "agent session"; children: (trace: Trace) => ReactNode }) {
  const query = useTrace(isIssueRef(identifier) ? identifier : null);
  if (!isIssueRef(identifier) || (query.error instanceof ApiError && query.error.status === 404)) return <Gone title="No such ask" />;
  if (query.data) return <>{children(query.data)}</>;
  if (query.isError) return <>
    <h2 className="sr-only capitalize">{what}</h2>
    <p role="alert" className="flex flex-wrap items-center gap-3 p-5 text-[15px]">
      Couldn’t load this {what}.
      <Button variant="outline" onClick={() => query.refetch()}>Retry</Button>
    </p>
  </>;
  return <>
    <h2 className="sr-only capitalize">{what}</h2>
    <Skeleton aria-label="Loading" className="m-5 h-32" />
  </>;
}

function PartBody({ page, identifier }: { page: string; identifier: string }) {
  return <Loaded identifier={identifier} what="part">{(trace) => {
    const why = firstSentence(trace.issue.description);
    return <>
      <header className="flex flex-col gap-1 p-5">
        <h2 className={HEADING}>{trace.issue.title}</h2>
        {why && <p className="text-[14px] text-muted-foreground [overflow-wrap:anywhere]">{why}</p>}
      </header>
      <div className="flex flex-col gap-7 px-5 pb-10">
        <Progress trace={trace} page={page} />
        <section aria-label="Evidence" className="flex flex-col gap-2.5">
          <h2 className="text-[13px] font-medium text-muted-foreground">Evidence</h2>
          <EvidenceTab trace={trace} page={page} />
        </section>
        <Link href={issueHref(identifier)} className="w-fit text-[14px] font-medium underline underline-offset-4 [overflow-wrap:anywhere]">Open {trace.issue.title}</Link>
      </div>
    </>;
  }}</Loaded>;
}

function RunBody({ page, claim, owner, sessionId }: { page: string; claim: string; owner: string; sessionId?: string }) {
  if (!CLAIM.test(claim) || (sessionId !== undefined && !SPAN.test(sessionId))) return <Gone title="No such agent session" />;
  const links = { run: (id: string) => runHref(page, owner, id), session: (id: string, session: string) => runHref(page, owner, id, session) };
  return <Loaded identifier={owner} what="agent session">{(trace) => {
    const run = trace.runs.find((candidate) => candidate.id === claim);
    if (!run) return <Gone title="No such agent session" />;
    return <div className="px-5 pt-5 pb-10"><SessionView trace={trace} run={run} sessionId={sessionId} links={links} Heading="h2" /></div>;
  }}</Loaded>;
}
