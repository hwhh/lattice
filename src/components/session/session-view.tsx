"use client";

import { Info } from "lucide-react";
import Link from "next/link";
import type { ElementType } from "react";
import { Conversation, ConversationContent, ConversationEmptyState } from "@/components/ai-elements/conversation";
import { Message, MessageContent, MessageResponse } from "@/components/ai-elements/message";
import { Tool, ToolGroup, type ToolCall } from "@/components/ai-elements/tool";
import { Criteria } from "@/components/ask/evidence-tab";
import { PlanBrief } from "@/components/ask/plan-tab";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ApiError, useTranscript, type Trace } from "@/lib/api";
import type { TranscriptRow } from "@/lib/api-types";
import { approxUsd } from "@/lib/domain/money";
import { runTitle, runView } from "@/lib/domain/route";
import { formatDuration } from "@/lib/domain/runs";
import { cn } from "@/lib/utils";

type Run = Trace["runs"][number];
type Span = NonNullable<Run["spans"]>;

export const CLAIM = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export const SPAN = /^[a-z0-9]{1,64}$/;
const STAGE: Record<Run["stage"], string> = { plan: "Plan", build: "Build", verify: "Check", merge: "Merge", answer: "Answer" };
const STATUS: Record<Span["status"], string> = { open: "Working", ok: "Finished", error: "Error", interrupted: "Interrupted" };
const EXPLORING = new Set(["Read", "Grep", "Glob"]);
const compact = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 });

export const sessionHref = (issue: string, run: string, session?: string) =>
  `/session?${new URLSearchParams({ issue, run, ...(session ? { session } : {}) })}`;

export function sessionsOf(tree: Span | null): Span[] {
  if (!tree) return [];
  return tree.kind === "session" ? [tree] : tree.children.flatMap(sessionsOf);
}

/** Where the Tries and Sessions pills go: the `/session` page, or the sheet. */
export type SessionLinks = { run: (claim: string) => string; session: (claim: string, session: string) => string };

const ROLES: Record<string, string> = { scope: "Reading the code", planner: "Writing the plan", critic: "Critic", oracle: "Answering", worker: "Agent" };

/** Each session by its role, numbered when a role ran more than once: "Writing the plan (2)". Before sessions were named by role,
 * a plan run named every session planner, so several planner sessions and no other role read Session 1, Session 2. */
export function sessionNames(sessions: Span[]): Map<string, string> {
  if (sessions.length > 1 && sessions.every((session) => session.name === "planner")) {
    return new Map(sessions.map((session, index) => [session.id, `Session ${index + 1}`]));
  }
  const seen = new Map<string, number>();
  return new Map(sessions.map((session) => {
    const n = (seen.get(session.name) ?? 0) + 1;
    seen.set(session.name, n);
    const role = ROLES[session.name] ?? session.name;
    return [session.id, n > 1 ? `${role} (${n})` : role];
  }));
}

/** A session's model, time so far (counted to the trace's `now` while it runs) and, once it has ended, its price. */
export function sessionMeta(run: Run, session: Span, now: string): string {
  const running = session.endMs === null && session.status === "open" && run.state === "active";
  const time = session.endMs !== null ? session.endMs - session.startMs
    : running ? Date.parse(now) - Date.parse(run.claimedAt) - session.startMs : null;
  return [session.attrs?.model, time !== null && time >= 0 && formatDuration(time), !running && approxUsd(session.costUsd)].filter(Boolean).join(" · ");
}

function Pills({ label, items }: { label: string; items: { key: string; label: string; href: string; current: boolean }[] }) {
  if (items.length < 2) return null;
  return (
    <nav aria-label={label} className="flex flex-wrap gap-1">
      {items.map((item) => (
        <Link key={item.key} href={item.href} scroll={false} aria-current={item.current ? "page" : undefined}
          className={cn("rounded-full px-3 py-1 text-[12.5px] text-muted-foreground transition-colors hover:text-foreground",
            item.current && "bg-foreground font-medium text-background hover:text-background")}>
          {item.label}
        </Link>
      ))}
    </nav>
  );
}

/** One run as a session view: its tries and sessions, what it cost, what it said, and the chosen session's transcript. A run with no sessions shows its summary instead, or while it runs, that its agent is starting. */
export function SessionView({ trace, run, sessionId, links, Heading = "h1" }: { trace: Trace; run: Run; sessionId?: string; links: SessionLinks; Heading?: ElementType }) {
  const sessions = sessionsOf(run.spans);
  const session = sessionId === undefined ? sessions[0] : sessions.find((candidate) => candidate.id === sessionId);
  const label = sessionNames(sessions);
  const title = `${runTitle(trace.runs, run)}${session && sessions.length > 1 ? ` · ${label.get(session.id)}` : ""}`;
  const tries = trace.runs.filter((other) => other.stage === run.stage);
  const plan = trace.plan && !("unreadable" in trace.plan) && run.stage === "plan" && trace.plan.runId === run.id ? trace.plan : null;
  return <div className="flex flex-col gap-7">
    <header className="flex flex-col gap-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-1">
          <Heading className="text-[28px] leading-[1.15] font-semibold tracking-[-0.025em]">{title}</Heading>
          <p className="text-[15px] text-muted-foreground [overflow-wrap:anywhere]">{trace.issue.title}</p>
        </div>
        <Pills label="Tries" items={tries.map((other, index) => ({ key: other.id, label: `Try ${index + 1}`, href: links.run(other.id), current: other.id === run.id }))} />
      </div>
      <Pills label="Sessions" items={sessions.map((other) => ({ key: other.id, label: label.get(other.id)!, href: links.session(run.id, other.id), current: other.id === session?.id }))} />
      <RunMeta facts={session ? sessionFacts(run, session) : runFacts(trace, run)} />
    </header>
    {plan && <section aria-label="The plan" className="flex flex-col gap-2.5">
      <h2 className="text-[13px] font-medium text-muted-foreground">The plan</h2>
      <PlanBrief plan={plan} />
    </section>}
    {!plan && run.said && <section aria-label="TL;DR" className="flex flex-col gap-1.5">
      <h2 className="text-[13px] font-medium text-muted-foreground">TL;DR</h2>
      {/* One paragraph per line: a single newline is only a soft break in markdown. */}
      <MessageResponse>{run.said.replaceAll("\n", "\n\n")}</MessageResponse>
    </section>}
    {session ? <Transcript issue={trace.issue.identifier} claim={run.id} sessionId={session.id} />
      : sessionId !== undefined ? <p className="text-[15px] text-muted-foreground">No session {sessionId} on this run.</p>
      : run.state === "active" ? <p role="status" className="text-[15px] text-muted-foreground">The agent is starting; its transcript appears here as soon as it reports.</p>
      : trace.proof?.runId === run.id && <section aria-label="Proof" className="flex flex-col gap-2.5 text-[14px]">
        <h2 className="text-[13px] font-medium text-muted-foreground">Done when</h2><Criteria proof={trace.proof} />
      </section>}
  </div>;
}

type Fact = { label: string; value: string; sub?: string };

/** What a run or session cost and did: the one muted line under the title, and the full list behind Details. Unknown parts are left out. */
function sessionFacts(run: Run, session: Span): Fact[] {
  const { attrs, tokens } = session;
  const turns = attrs?.turns;
  const mode = attrs?.mode === "resume" ? "resumed" : attrs?.mode === "fallback" ? "fallback" : undefined;
  return [
    { label: "Model", value: attrs?.model ?? "", sub: [attrs?.family, mode].filter(Boolean).join(" · ") },
    { label: "Time", value: session.endMs === null ? "Working" : formatDuration(session.endMs - session.startMs), sub: turns === undefined ? undefined : `${turns} ${turns === 1 ? "turn" : "turns"}` },
    { label: "Tokens", value: tokens ? compact.format(tokens.input + tokens.output + tokens.cacheRead + tokens.cacheCreation) : "",
      sub: tokens ? `${compact.format(tokens.input + tokens.cacheCreation)} in · ${compact.format(tokens.output)} out · ${compact.format(tokens.cacheRead)} cached` : undefined },
    { label: "Cost", value: costOf(session.costUsd), sub: "at API rates" },
    { label: "Outcome", value: STATUS[session.status], sub: run.view.label },
  ];
}

/** A run with no session of its own to read: what it was, from the run itself. */
function runFacts(trace: Trace, run: Run): Fact[] {
  const tokens = run.tokens && run.tokens.input + run.tokens.output + run.tokens.cacheRead + run.tokens.cacheCreation;
  return [
    { label: "Stage", value: STAGE[run.stage] },
    { label: "Model", value: run.models.join(", ") },
    { label: "Time", value: run.durationMs > 0 ? formatDuration(run.durationMs) : "" },
    { label: "Tokens", value: tokens ? compact.format(tokens) : "" },
    { label: "Cost", value: costOf(run.costUsd), sub: "at API rates" },
    { label: "Outcome", value: runView(trace, run).label },
  ];
}

const costOf = (usd: number | null | undefined) => (approxUsd(usd) === "—" ? "" : approxUsd(usd));

function RunMeta({ facts }: { facts: Fact[] }) {
  const known = facts.filter((fact) => fact.value);
  const line = ["Model", "Time", "Cost", "Outcome"].flatMap((label) => known.find((fact) => fact.label === label)?.value ?? []);
  if (!known.length) return null;
  return <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-muted-foreground">
    <p className="min-w-0 font-mono [overflow-wrap:anywhere]">{line.join(" · ")}</p>
    <Popover>
      <PopoverTrigger asChild><Button variant="ghost" size="sm" className="h-7 gap-1.5 px-2 text-[13px] text-muted-foreground"><Info className="size-3.5" />Details</Button></PopoverTrigger>
      <PopoverContent align="start" aria-label="Run details">
        <dl className="grid grid-cols-[4.5rem_minmax(0,1fr)] gap-x-3 gap-y-2.5 text-[13px]">
          {known.map((fact) => <div key={fact.label} className="contents">
            <dt className="text-muted-foreground">{fact.label}</dt>
            <dd className="[overflow-wrap:anywhere]">{fact.value}{fact.sub && <span className="block text-[12px] text-muted-foreground">{fact.sub}</span>}</dd>
          </div>)}
        </dl>
      </PopoverContent>
    </Popover>
  </div>;
}

type Block = { kind: "text" | "truncated"; text: string } | { kind: "tool"; call: ToolCall } | { kind: "explored"; calls: ToolCall[] };

/** Consecutive reads and searches fold into one Explored block; any other tool call stands alone. */
export function blocks(rows: readonly TranscriptRow[]): Block[] {
  const out: Block[] = [];
  for (const row of rows) {
    if (row.kind !== "tool") {
      out.push(row);
      continue;
    }
    const call = { name: row.name, detail: row.detail };
    const last = out.at(-1);
    if (!EXPLORING.has(call.name)) out.push({ kind: "tool", call });
    else if (last?.kind === "explored") last.calls.push(call);
    else if (last?.kind === "tool" && EXPLORING.has(last.call.name)) out[out.length - 1] = { kind: "explored", calls: [last.call, call] };
    else out.push({ kind: "tool", call });
  }
  return out;
}

function Transcript({ issue, claim, sessionId }: { issue: string; claim: string; sessionId: string }) {
  const { data, error, refetch, isFetching } = useTranscript(issue, claim);
  const quiet = (text: string) => <ConversationEmptyState>{text}</ConversationEmptyState>;
  if (error instanceof ApiError && error.status === 403) return quiet("Only the owner can see transcripts.");
  if (error) return <div className="flex flex-wrap items-center gap-3">
    {quiet("Couldn’t load the transcript.")}
    <Button variant="outline" size="sm" disabled={isFetching} onClick={() => void refetch()}>Retry</Button>
  </div>;
  if (!data) return <p role="status" className="text-[15px] text-muted-foreground">Loading transcript…</p>;
  const rows = data.sessions.find((entry) => entry.id === sessionId)?.rows ?? [];
  if (!rows.length) return quiet(data.live ? "Working; nothing said yet." : "This session kept no transcript; the summary above is what it left.");
  return (
    <Conversation aria-label="Transcript">
      <ConversationContent>
        {blocks(rows).map((block, index) => {
          if (block.kind === "explored") return <ToolGroup key={index} calls={block.calls} />;
          if (block.kind === "tool") return <Tool key={index} {...block.call} />;
          if (block.kind === "truncated") return <p key={index} className="border-t pt-4 text-[13px] text-muted-foreground [overflow-wrap:anywhere]">{block.text}</p>;
          return <Message key={index} from="assistant"><MessageContent><MessageResponse>{block.text}</MessageResponse></MessageContent></Message>;
        })}
      </ConversationContent>
    </Conversation>
  );
}
