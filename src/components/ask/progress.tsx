"use client";

import { ChevronRight } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { sessionMeta, sessionNames, sessionsOf } from "@/components/session/session-view";
import { Skeleton } from "@/components/ui/skeleton";
import { StationGlyph } from "@/components/workspace/route";
import { useTitles, useTrace, type Trace } from "@/lib/api";
import type { LeafState } from "@/lib/api-types";
import { allTogetherState, childColumns, groupRuns, groupTitle, hasLiveCheck, isPlanning, liveCheck, partView, partHref, planState, runHref, runView, taskOf, workRuns, workView, type RunGroup } from "@/lib/domain/route";
import { firstSentence, outcome } from "@/lib/domain/story";
import { cn } from "@/lib/utils";

type Run = Trace["runs"][number];
type Session = NonNullable<Run["spans"]>;

const META = "shrink-0 font-mono text-xs text-muted-foreground";

/** What the agent said, first sentence; a send-back keeps its outcome in front so a replaced line never reads as a success. */
function runLine(run: Run, label: string) {
  if (!run.said) return label;
  return run.view.class === "rework" || run.view.class === "replan" ? `${label} · ${firstSentence(outcome(run.said))}` : firstSentence(outcome(run.said));
}

type RowTrace = Pick<Trace, "issue" | "runs" | "parks" | "liveness">;

function RunRow({ page, trace, group, children }: { page: string; trace: RowTrace; group: RunGroup; children?: ReactNode }) {
  const { run } = group;
  const { glyph, label } = runView(trace, run);
  const line = runLine(run, label);
  const body = <>
    <StationGlyph state={glyph} check className="size-3.5" />
    <span className="flex min-w-40 flex-1 flex-col gap-0.5">
      <span className="font-medium">{groupTitle(trace, group)}</span>
      <span className={cn("text-[13px] [overflow-wrap:anywhere]", glyph === "needs-you" ? "text-waiting-foreground" : "text-muted-foreground")}>{line}</span>
    </span>
  </>;
  const row = "flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg px-2 py-2";
  return <li>
    <Link href={runHref(page, trace.issue.identifier, run.id)} scroll={false} className={cn(row, "transition-colors hover:bg-muted/60")}>{body}</Link>
    {children}
  </li>;
}

const SESSION_STATE: Record<Session["status"], LeafState> = { open: "running", ok: "done", error: "blocked", interrupted: "blocked" };

/** The sessions inside a run in launch order (reading the code, writing the plan, critic); `now` adds each one's model, time and price,
 * `said` a line under it. */
export function Sessions({ run, now, said, className }: { run: Run; now?: string; said?: (session: Session) => ReactNode; className?: string }) {
  const sessions = sessionsOf(run.spans);
  const label = sessionNames(sessions);
  return <ul aria-label="Sessions" className={cn("flex flex-col", className)}>
    {sessions.map((session) => <li key={session.id} className="flex flex-col gap-1 px-2 py-1 text-[13px]">
      <span className="flex flex-wrap items-center gap-x-3">
        <StationGlyph state={SESSION_STATE[session.status]} className="size-2" />
        <span className="min-w-0 flex-1">{label.get(session.id)}</span>
        {now && <span className={META}>{sessionMeta(run, session, now)}</span>}
      </span>
      {said?.(session)}
    </li>)}
  </ul>;
}

function Runs({ page, trace, runs, sessions }: { page: string; trace: RowTrace; runs: Run[]; sessions?: boolean }) {
  if (!runs.length) return <p className="px-2 py-2 text-[13px] text-muted-foreground">Nothing has started here yet.</p>;
  return <ul aria-label="Agents" className="flex flex-col">
    {groupRuns(trace, runs).map((group) => <RunRow key={group.run.id} page={page} trace={trace} group={group}>{sessions && sessionsOf(group.run.spans).length > 0 && <Sessions run={group.run} className="ml-8 pb-1" />}</RunRow>)}
  </ul>;
}

/** A part's own runs, fetched only once its item is open. */
function PartRuns({ page, identifier, title }: { page: string; identifier: string; title: string }) {
  const query = useTrace(identifier);
  if (query.data) return <>
    <Runs page={page} trace={query.data} runs={query.data.runs} />
    <Link href={partHref(page, identifier)} scroll={false} className="mx-2 mt-1 inline-block text-[13px] underline underline-offset-4 [overflow-wrap:anywhere]">Open {title}</Link>
  </>;
  if (query.isError) return <p role="alert" className="flex flex-wrap items-center gap-3 px-2 py-2 text-[13px]">
    Couldn’t load {title}.
    <Button size="sm" variant="outline" onClick={() => query.refetch()}>Retry</Button>
  </p>;
  return <Skeleton aria-label="Loading" className="mx-2 my-2 h-10" />;
}

function Item({ state, title, line, children }: { state: LeafState; title: string; line: string; children: ReactNode }) {
  return <li>
    <Collapsible>
      <CollapsibleTrigger className="group flex w-full items-center gap-3.5 rounded-xl px-1 py-3 text-left transition-colors hover:bg-muted/60">
        <StationGlyph state={state} check className="size-4" />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="font-medium [overflow-wrap:anywhere]">{title}</span>
          <span className={cn("text-[13px] [overflow-wrap:anywhere]", state === "needs-you" ? "text-waiting-foreground" : "text-muted-foreground")}>{line}</span>
        </span>
        <ChevronRight aria-hidden className="size-4 shrink-0 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent className="pb-2 pl-8">{children}</CollapsibleContent>
    </Collapsible>
  </li>;
}

/** The ask as a to-do list; `page` is the ask page whose sheet its runs and parts open in: its plan, each part (in the Map's order), the parts together and the live check, each opening onto the agents that did it. */
export function Progress({ trace, page }: { trace: Trace; page: string }) {
  const { children, runs } = trace;
  const titles = useTitles(trace);
  const live = liveCheck(trace);
  const planning = isPlanning(trace);
  const own = partView(trace, trace.leaf, trace.liveness === "live", titles);
  const all = allTogetherState(trace);
  const work = workRuns(runs);
  const view = workView(trace, titles);
  const byId = new Map(children.map((part) => [part.identifier, part]));
  const parts = childColumns(children, trace.edges).flat().map((id) => byId.get(id)!);
  return <section aria-label="Progress">
    <ul className="flex flex-col divide-y">
      <Item state={planning ? own.glyph : planState(trace)} title="Plan" line={planning ? own.line : trace.plan ? "Planned" : "Not planned yet"}>
        <Runs page={page} trace={trace} runs={runs.filter((run) => run.stage === "plan")} sessions />
      </Item>
      {parts.map((part) => {
        const { glyph, line } = partView(trace, part, trace.liveness === "live", titles);
        return <Item key={part.identifier} state={glyph} title={part.title} line={line}>
          <PartRuns page={page} identifier={part.identifier} title={part.title} />
        </Item>;
      })}
      {children.length > 0 && <Item state={all} title="All together" line={all === "done" ? "Every part is done" : "Waiting for the parts"}>
        <p className="px-2 py-2 text-[13px] text-muted-foreground">The ask is whole once every part is done.</p>
      </Item>}
      {(children.length === 0 || work.length > 0) && <Item state={view.glyph} title={taskOf(trace)} line={view.line}>
        <Runs page={page} trace={trace} runs={work} />
      </Item>}
      {hasLiveCheck(trace) && <Item state={live.state} title="Live check" line={live.word.charAt(0).toUpperCase() + live.word.slice(1)}>
        <Runs page={page} trace={trace} runs={runs.filter((run) => run.liveCheck)} />
      </Item>}
    </ul>
  </section>;
}
