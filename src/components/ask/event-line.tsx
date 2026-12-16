import Link from "next/link";
import { StationGlyph } from "@/components/workspace/route";
import type { LeafState } from "@/lib/api-types";
import { partHref, runHref } from "@/lib/domain/route";
import { firstSentence, type StoryEvent } from "@/lib/domain/story";
import { working } from "@/lib/domain/words";

/** `alone` is the line's title when the event is the ask's own; a part's line is titled by the part and ends with `word`. */
type Line = { glyph: LeafState; alone: string; word: string; why?: string | null };

const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);
const line = (glyph: LeafState, word: string, why?: string | null): Line => ({ glyph, alone: capital(word), word, why });

function attemptLine(event: Extract<StoryEvent, { kind: "attempt" }>, live: boolean): Line {
  if (event.outcome === "merged") return line("done", "merged");
  if (event.outcome === "sent-back") return line("blocked", event.count > 1 ? `sent back ${event.count} times` : "sent back", event.why);
  if (event.working) return live ? line("running", working(event.working)) : line("queued", "started");
  return line("done", event.verified ? "checked" : "built");
}

function eventLine(event: StoryEvent, live: boolean): Line {
  switch (event.kind) {
    case "attempt": return attemptLine(event, live);
    case "planned": return line("done", "planned");
    case "replanned": return line("blocked", "planning again", event.why);
    case "merged": return line("done", "merged");
    case "live-check":
      if (event.outcome === "failed") return line("blocked", "live check failed", event.why);
      if (event.outcome === "passed") return line("done", "live check passed");
      return line(live ? "running" : "queued", "live check started");
    case "answered-question": return line("done", "answered");
    case "asked": case "scoped": case "answered": return event.items.length > 0 ? line("blocked", "asked", event.items[0].q) : line("blocked", "stopped", event.why);
    case "waiting": {
      const times = event.count ? ` ${event.count} times` : "", causes = (event.whys ?? [event.why]).join(" · ");
      return event.part ? line("blocked", `waited${times}`, causes) : { glyph: "blocked", alone: causes, word: "", why: times.trim() };
    }
    case "closed": return line("blocked", "closed", event.why);
    case "canceled": return line("blocked", "canceled");
    case "done": return line("done", "done");
  }
}

/** The run an event last reached, for the pane that shows it. */
const latestRun = (event: StoryEvent) => ("runIds" in event ? event.runIds.at(-1) : "runId" in event ? event.runId : undefined);

/** One thing that happened, as one quiet line; it opens the part, or the ask's own run, in the pane. */
export function EventLine({ event, page, live }: { event: StoryEvent; page: string; live: boolean }) {
  const { glyph, alone, word, why } = eventLine(event, live);
  const run = latestRun(event);
  const href = event.part ? partHref(page, event.part.identifier) : run && runHref(page, page, run);
  const body = <>
    <StationGlyph state={glyph} className="size-3" />
    <span className="min-w-0 truncate text-foreground">{event.part?.title ?? alone}</span>
    {why && <span className="hidden min-w-0 flex-1 truncate sm:block">{firstSentence(why)}</span>}
    {event.part && <span className="ml-auto shrink-0 text-[13px]">{word}</span>}
  </>;
  const row = "-mx-2 flex items-center gap-3 rounded-lg px-2 py-1.5 text-sm text-muted-foreground";
  return href ? <Link href={href} scroll={false} className={`${row} transition-colors hover:bg-muted/60`}>{body}</Link> : <p className={row}>{body}</p>;
}
