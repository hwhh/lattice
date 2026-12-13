"use client";

import { ChevronRight } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { StationGlyph } from "@/components/workspace/route";
import type { Checklist as Card, Item } from "@/lib/domain/checklist";
import { cn } from "@/lib/utils";

/** More rows than this and the finished ones, and the ones still to come, fold to one line each. */
const MOST = 8;

const ROW = "flex min-h-10 w-full items-center gap-3.5 rounded-xl px-2.5 py-1.5 text-left text-[15px]";

function Row({ item }: { item: Item }) {
  const quiet = item.glyph === "queued" || item.glyph === "done" || item.todo;
  const body = <>
    <StationGlyph state={item.glyph} check className="size-4.5" />
    <span className={cn("min-w-0 flex-1 [overflow-wrap:anywhere]", quiet && "text-muted-foreground", (item.glyph === "running" || item.glyph === "needs-you") && "font-medium")}>{item.title}</span>
    {item.word
      ? <span className={cn("shrink-0 text-[13px]", item.glyph === "needs-you" ? "text-waiting-foreground" : "text-muted-foreground")}>{item.word}</span>
      : <span className="sr-only">{item.glyph === "done" ? "Done" : "To do"}</span>}
  </>;
  return <li>
    {item.href ? <Link href={item.href} scroll={false} className={cn(ROW, "transition-colors hover:bg-muted/60")}>{body}</Link> : <p className={ROW}>{body}</p>}
    {item.why && <p className="line-clamp-1 pr-2.5 pl-10.5 text-[13px] text-muted-foreground">{item.why}</p>}
  </li>;
}

/** Rows of one state as one line, opening in place. */
function Group({ items, glyph, label }: { items: Item[]; glyph: Item["glyph"]; label: string }) {
  const [open, setOpen] = useState(false);
  if (items.length === 0) return null;
  return <li>
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className={cn(ROW, "group text-muted-foreground transition-colors hover:bg-muted/60")}>
      <StationGlyph state={glyph} check className="size-4.5" />
      <span className="min-w-0 flex-1">{items.length} {label}</span>
      <ChevronRight aria-hidden className="size-3.5 shrink-0 transition-transform group-aria-expanded:rotate-90" />
    </button>
    {open && <ul className="max-h-56 overflow-auto pl-3.5">{items.map((item) => <Row key={item.key} item={item} />)}</ul>}
  </li>;
}

/** The ask's progress as one card that ticks itself off: what the plan said, then a row per part or stage. */
export function Checklist({ card }: { card: Card }) {
  const { intro, items } = card;
  const long = items.length > MOST;
  const done = items.filter((item) => item.glyph === "done");
  const queued = items.filter((item) => (item.glyph === "queued" || item.todo) && !item.open);
  return <section aria-label="Checklist" className="flex flex-col gap-2.5 rounded-[20px] border px-3 pt-4 pb-2.5">
    {intro && <p className="px-2.5 [overflow-wrap:anywhere]">
      {intro.text}{" "}
      <Link href={intro.href} scroll={false} className="text-sm text-muted-foreground underline underline-offset-4">See the plan</Link>
    </p>}
    <ul>
      {long && <Group items={done} glyph="done" label="done" />}
      {items.filter((item) => !long || !(done.includes(item) || queued.includes(item))).map((item) => <Row key={item.key} item={item} />)}
      {long && <Group items={queued} glyph="queued" label="to go" />}
    </ul>
  </section>;
}
