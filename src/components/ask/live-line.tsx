"use client";

import { ChevronRight } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Tool, ToolGroup } from "@/components/ai-elements/tool";
import { blocks } from "@/components/session/session-view";
import { StationGlyph } from "@/components/workspace/route";
import { useTitles, useTranscript, type Trace } from "@/lib/api";
import { stepWords, workingNow, type Working } from "@/lib/domain/checklist";
import { formatDuration } from "@/lib/domain/runs";
import { askStatus, parkWord } from "@/lib/domain/story";
import { partGlyph } from "@/lib/domain/route";

const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);
const RECENT = 8;

/** How long a claim has run, counting from the server's clock at the last read: the browser's own clock may be wrong. It ticks here, so the thread does not render each second. */
function Elapsed({ since, now }: { since: string; now: string }) {
  const base = Math.max(0, Date.parse(now) - Date.parse(since));
  const [ms, setMs] = useState(base);
  useEffect(() => {
    const start = performance.now();
    const tick = () => setMs(base + performance.now() - start);
    tick();
    const timer = setInterval(tick, 1000);
    return () => clearInterval(timer);
  }, [base]);
  return <time className="tabular-nums">{formatDuration(ms)}</time>;
}

/** The newest tool calls of one claim, only for the owner: nobody else may read a transcript, and a session may keep none. */
function useSteps({ issue, claim }: Working, owner: boolean) {
  const read = useTranscript(issue, owner ? claim : null, true);
  // A failed read keeps the data of the one before it, which is no longer what the team is doing.
  const rows = read.isError ? [] : read.data?.sessions.flatMap((session) => session.rows) ?? [];
  return rows.filter((row) => row.kind === "tool");
}

function Recent({ item, owner }: { item: Working; owner: boolean }) {
  const steps = blocks(useSteps(item, owner).slice(-RECENT));
  return <li className="flex flex-col gap-2">
    <p className="flex flex-wrap items-baseline gap-x-2 text-sm">
      <span className="min-w-0 font-medium [overflow-wrap:anywhere]">{item.title}</span>
      <span className="text-[13px] text-muted-foreground">{capital(item.stage)}</span>
    </p>
    {steps.map((block, index) => block.kind === "explored" ? <ToolGroup key={index} calls={block.calls} /> : block.kind === "tool" ? <Tool key={index} {...block.call} /> : null)}
  </li>;
}

/** What the team is doing now: its newest recorded step and how long the stage has run; a click opens the recent steps of every part at work. */
function Running({ items, now, owner }: { items: Working[]; now: string; owner: boolean }) {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const [first, ...rest] = items;
  const step = useSteps(first, owner).at(-1);
  return <div className="relative" onKeyDown={(event) => {
    if (event.key !== "Escape" || !open) return;
    setOpen(false);
    button.current?.focus();
  }}>
    {open && <ul id="recent-steps" aria-label="Recent steps" className="absolute inset-x-0 bottom-full mb-1 flex max-h-[50vh] flex-col gap-4 overflow-auto rounded-2xl border bg-background p-4 shadow-lg">
      {items.map((item) => <Recent key={item.claim} item={item} owner={owner} />)}
    </ul>}
    <button ref={button} type="button" aria-expanded={open} aria-controls="recent-steps" onClick={() => setOpen(!open)}
      className="group flex min-h-10 w-full items-center gap-2.5 rounded-xl px-2 text-left text-[13px] text-muted-foreground transition-colors hover:bg-muted/60 hover:text-foreground">
      <StationGlyph state="running" className="size-3" />
      {step?.kind === "tool" && <span className="min-w-0 flex-1 truncate">{stepWords(step)}</span>}
      <span className={step ? "shrink-0" : "min-w-0 flex-1 truncate"}>{capital(first.stage)} for <Elapsed since={first.since} now={now} /></span>
      {rest.length > 0 && <span className="shrink-0">and {rest.length} more</span>}
      <ChevronRight aria-hidden className="size-3.5 shrink-0 transition-transform group-aria-expanded:rotate-90" />
    </button>
  </div>;
}

/** The line above the message box. With nothing running it says how the ask stands, unless that only repeats what is above it: the ask is done, or a question waits. */
export function LiveLine({ trace, owner, halted }: { trace: Trace; owner: boolean; halted: string | null }) {
  const titles = useTitles(trace);
  const items = workingNow(trace);
  if (items.length > 0) return <Running items={items} now={trace.now} owner={owner} />;
  if (trace.issue.status === "done" || trace.parks.some((park) => park.questions.length > 0 && parkWord(park) !== "Waiting")) return null;
  return <p role="status" aria-label="Now" className="flex items-start gap-2.5 px-2 text-[13px] text-muted-foreground [overflow-wrap:anywhere]">
    <StationGlyph state={partGlyph(trace, trace.leaf)} className="mt-1 size-3" />
    {askStatus(trace, titles)}{halted && trace.leaf.state === "queued" && ` ${halted}`}
  </p>;
}
