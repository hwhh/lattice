"use client";

import Link from "next/link";
import { X } from "lucide-react";
import { Tabs as TabsPrimitive } from "radix-ui";
import { BehindTheScenes } from "@/components/ask/behind-the-scenes";
import { EvidenceTab } from "@/components/ask/evidence-tab";
import { PlanTab } from "@/components/ask/plan-tab";
import { StationGlyph } from "@/components/workspace/route";
import type { Trace } from "@/lib/api";
import type { LeafState } from "@/lib/api-types";
import { approxUsd } from "@/lib/domain/money";
import { allTogetherState, childColumns, hasLiveCheck, isPlanning, liveCheck, partView, partHref, planParts, planState, runHref, taskOf, workView } from "@/lib/domain/route";
import { formatDuration } from "@/lib/domain/runs";
import { cn } from "@/lib/utils";

const TABS = [["map", "Map"], ["plan", "Plan"], ["evidence", "Evidence"]] as const;

const PANEL = "min-h-0 flex-1 overflow-y-auto p-5";

/** One card on the Map; with an `href` it opens that part or run. `demo` is what the plan says this piece will show. */
function Card({ href, label, title, demo, glyph, line, linked = [] }: { href?: string; label?: string; title: string; demo?: string | null; glyph: LeafState; line: string; linked?: string[] }) {
  const className = cn("flex w-36 flex-col gap-1 rounded-xl border bg-card p-2.5 text-left", href && "transition-colors hover:bg-muted/60", glyph === "needs-you" && "border-waiting-halo");
  const body = <>
    {label && <span className="font-mono text-[11px] text-muted-foreground">{label}</span>}
    <span className="line-clamp-2 text-[12.5px] leading-snug font-medium [overflow-wrap:anywhere]">{title}</span>
    {demo && <span className="line-clamp-2 text-[11px] text-muted-foreground [overflow-wrap:anywhere]">{demo}</span>}
    <span className={cn("flex items-start gap-1.5 text-[11px]", glyph === "needs-you" ? "text-waiting-foreground" : "text-muted-foreground")}>
      <StationGlyph state={glyph} className="mt-[3px]" /><span className="min-w-0 [overflow-wrap:anywhere]">{line}</span>
    </span>
    {linked.length > 0 && <span className="text-[11px] text-muted-foreground [overflow-wrap:anywhere]">linked with {linked.join(", ")}</span>}
  </>;
  return href ? <Link href={href} scroll={false} className={className}>{body}</Link> : <div className={className}>{body}</div>;
}

/** A stop on the Map; with a `href` (its run) it opens that run in the sheet. */
function Stop({ state, label, href }: { state: LeafState; label: string; href?: string }) {
  const className = "flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-[12px]";
  const body = <><StationGlyph state={state} />{label}</>;
  return href ? <Link href={href} scroll={false} className={cn(className, "transition-colors hover:bg-muted/60")}>{body}</Link> : <span className={className}>{body}</span>;
}
const Joint = () => <span aria-hidden className="h-px w-3 shrink-0 bg-border" />;

/** The direct children in wave columns, blocker before dependent, between the plan and the stops that close the ask. */
function MapTab({ trace }: { trace: Trace }) {
  const { children, effort, prs } = trace;
  const byId = new Map(children.map((part) => [part.identifier, part]));
  const columns = childColumns(children, trace.edges);
  const live = liveCheck(trace);
  const stopHref = (run: Trace["runs"][number] | undefined) => run && runHref(trace.issue.identifier, trace.issue.identifier, run.id);
  const liveStop = <><Joint /><Stop state={live.state} label={`Live check · ${live.word}`} href={live.runId ? runHref(trace.issue.identifier, trace.issue.identifier, live.runId) : undefined} /></>;
  const planRun = trace.plan ? trace.runs.find((run) => run.id === trace.plan?.runId) : trace.runs.findLast((run) => run.stage === "plan");
  const planStop = <Stop state={planState(trace)} label="Plan" href={stopHref(planRun)} />;
  const chunks = planParts(trace.plan)?.chunks ?? [];
  const demoOf = (chunkId: string | null) => chunks.find((chunk) => chunk.id === chunkId)?.demo;
  const whole = workView(trace);
  const shape = columns.length === 1 ? "built side by side" : columns.every((column) => column.length === 1) ? "built one after another" : `built in ${columns.length} waves`;
  return <div className="flex flex-col gap-4">
    {children.length > 0 ? <>
      <p className="text-[14px] [overflow-wrap:anywhere]">Split into {children.length} {children.length === 1 ? "part." : `parts, ${shape}.`}</p>
      <div className="overflow-x-auto">
        <div className="flex w-max items-center py-2">
          {planStop}
          {columns.map((column, index) => <div key={index} className="flex items-center"><Joint />
            <div className="flex flex-col gap-2.5">{column.map((id) => {
              const part = byId.get(id)!;
              const { glyph, line } = partView(trace, part, trace.liveness === "live", (name) => name);
              return <Card key={id} href={partHref(trace.issue.identifier, id)} label={id} title={part.title} demo={demoOf(part.chunkId)} glyph={glyph} line={line} linked={part.linked} />;
            })}</div>
          </div>)}
          <Joint /><Stop state={allTogetherState(trace)} label="All together" />
          {liveStop}
        </div>
      </div>
    </> : !trace.plan ? <p className="text-[14px] text-muted-foreground">Not planned yet.</p> : <>
      {planParts(trace.plan) && <p className="text-[14px]">Not split: small enough to build and check in one go.</p>}
      <div className="overflow-x-auto">
        <div className="flex w-max items-center py-2">
          {planStop}<Joint />
          <Card href={stopHref(trace.runs.findLast((run) => run.stage === "build" || run.stage === "answer"))} title={taskOf(trace)} glyph={whole.glyph} line={whole.line} />
          {hasLiveCheck(trace) && liveStop}
        </div>
      </div>
    </>}
    <p className="flex flex-wrap gap-x-4 gap-y-1 border-t pt-3 text-xs text-muted-foreground">
      {children.length > 0 && <span>{children.length} {children.length === 1 ? "part" : "parts"}</span>}
      <span>{prs.length} {prs.length === 1 ? "PR" : "PRs"}</span>
      <span>{formatDuration(effort.runMs)}</span>
      <span>{effort.costUsd === null ? "Cost —" : `${approxUsd(effort.costUsd)} at API rates${effort.costPartial ? " · partial" : ""}`}</span>
    </p>
  </div>;
}

const FRAME = "flex max-h-[calc(100vh-4rem)] min-w-0 flex-col overflow-hidden rounded-[18px] border bg-card shadow-lg";
const BAR = "flex shrink-0 items-center gap-5 border-b px-5 py-2.5";

const Hide = ({ onHide }: { onHide: () => void }) =>
  <button type="button" aria-label="Hide" onClick={onHide} className="ml-auto grid size-7 place-items-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"><X aria-hidden className="size-4" /></button>;

/** The floating panel beside the conversation: behind the scenes while the ask plans, then the work as a map, the plan, and the evidence. */
export function WorkPanel({ trace, onHide }: { trace: Trace; onHide: () => void }) {
  if (isPlanning(trace)) return <section aria-label="Behind the scenes" className={FRAME}>
    <div className={BAR}><h2 className="text-sm font-medium">Behind the scenes</h2><Hide onHide={onHide} /></div>
    <div className={PANEL}><BehindTheScenes trace={trace} /></div>
  </section>;
  return <TabsPrimitive.Root defaultValue="map" asChild>
    <section aria-label="The work" className={FRAME}>
      <div className={BAR}>
        <TabsPrimitive.List className="flex items-center gap-5">
          {TABS.map(([key, label]) => <TabsPrimitive.Trigger key={key} value={key}
            className="text-sm font-medium text-muted-foreground hover:text-foreground data-[state=active]:text-foreground">{label}</TabsPrimitive.Trigger>)}
        </TabsPrimitive.List>
        <Hide onHide={onHide} />
      </div>
      <TabsPrimitive.Content value="map" className={PANEL}><MapTab trace={trace} /></TabsPrimitive.Content>
      <TabsPrimitive.Content value="plan" className={PANEL}><PlanTab trace={trace} /></TabsPrimitive.Content>
      <TabsPrimitive.Content value="evidence" className={PANEL}><EvidenceTab trace={trace} page={trace.issue.identifier} /></TabsPrimitive.Content>
    </section>
  </TabsPrimitive.Root>;
}
