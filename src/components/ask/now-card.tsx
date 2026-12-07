"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { AskAnswer } from "@/components/ask/answer";
import { ParkAnswer } from "@/components/ask/park-answer";
import { useSession, useUpdateIssue, type Trace } from "@/lib/api";
import type { TracePark } from "@/lib/api-types";
import { partView } from "@/lib/domain/route";
import { askStatus, outcome, parkWord } from "@/lib/domain/story";
import { cn } from "@/lib/utils";
import { StationGlyph } from "@/components/workspace/route";
import { WaitingCard } from "@/components/workspace/waiting-card";

/** An answered park: what was asked and what the owner said. It outlives the park, which leaves the trace once answered. */
interface Given { park: TracePark; answers: { index: number; answer: string }[] }

/** The card says what the status line says: P0 waits for the owner, P1 is stopped but still asks its question, P3 clears by itself: its cause is the headline and it offers no action beyond a send-back's Retry. */
function parkCard(park: TracePark) {
  const word = parkWord(park);
  if (word === "Waiting") return { passive: true, label: "Waiting · clears by itself" };
  return { label: word === "Needs you" ? "Waiting for you" : "Stopped" };
}

/** What the ask is about: the plan's goal, else the owner's words. */
function tldr(trace: Trace): string {
  const { plan } = trace;
  const goal = plan && !("unreadable" in plan) ? ("scope" in plan ? plan.scope.goal : plan.goal) : "";
  return goal || trace.words;
}

function Tldr({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const long = text.length > 240 || text.split("\n").length > 3;
  return <div className="max-w-[62ch] text-[15px] text-muted-foreground [overflow-wrap:anywhere]">
    <p className={cn("whitespace-pre-wrap", long && !open && "line-clamp-3")}>{text}</p>
    {long && <button type="button" onClick={() => setOpen(!open)} className="mt-1 text-sm text-foreground underline-offset-4 hover:underline">{open ? "Show less" : "Show more"}</button>}
  </div>;
}

function AnsweredPark({ given: { park, answers } }: { given: Given }) {
  return <section aria-label="Answered" className="flex flex-col gap-2 rounded-[20px] bg-muted/40 p-5">
    <p className="text-[13px] font-medium text-muted-foreground">Answered</p>
    <dl className="flex flex-col gap-2">
      {park.questions.map((question, index) => <div key={index} className="flex flex-col gap-0.5">
        <dt className="text-sm text-muted-foreground [overflow-wrap:anywhere]">{question.q}</dt>
        <dd className="whitespace-pre-wrap [overflow-wrap:anywhere]">{answers.find((given) => given.index === index)?.answer}</dd>
      </div>)}
    </dl>
  </section>;
}

function BacklogTriage({ trace }: { trace: Trace }) {
  const promote = useUpdateIssue();
  const cancel = useUpdateIssue();
  const ownPark = trace.parks.find((park) => park.identifier === trace.issue.identifier);
  if (trace.issue.status !== "backlog" || ownPark) return null;
  return (
    <section aria-label="Backlog triage" className="flex flex-wrap items-center justify-between gap-3 rounded-2xl bg-muted/40 px-4 py-3">
      <div className="flex flex-col gap-0.5">
        <span className="text-sm font-medium">In backlog · awaiting PM or owner triage</span>
        <span className="text-xs text-muted-foreground">Queue it now to start autonomous execution, or close if obsolete.</span>
      </div>
      <div className="flex items-center gap-2">
        <Button size="sm" disabled={promote.isPending} onClick={() => promote.mutate({ ref: trace.issue.id, status: "todo" })}>Queue work</Button>
        <Button size="sm" variant="outline" disabled={cancel.isPending} onClick={() => cancel.mutate({ ref: trace.issue.id, status: "canceled" })}>Close</Button>
      </div>
    </section>
  );
}

/** Where the ask stands, and everything it waits on: each open park in the tree is answered here, against its own issue and claim. */
export function NowCard({ trace, stale }: { trace: Trace; stale: boolean }) {
  const [notice, setNotice] = useState<string | null>(null);
  const [given, setGiven] = useState<Given[]>([]);
  // Every answer, like every park action, is an owner write: a member, or a session not yet known, only reads the question.
  const owner = useSession(true).data?.role === "owner";
  const running = !stale && trace.liveness === "live" && trace.leaves.some((leaf) => leaf.state === "running");
  const status = askStatus(trace);
  const goal = tldr(trace);
  const open = trace.parks.filter((park) => !given.some((done) => done.park.claimId === park.claimId));
  const waiting = open.some((park) => parkWord(park) === "Needs you");
  return <section aria-label="Now" className={cn("flex flex-col gap-4 rounded-[20px] border p-5 sm:p-6", waiting && "border-waiting-halo")}>
    <h2 className="flex items-start gap-2.5 text-xl leading-[1.3] font-semibold tracking-[-0.015em] [overflow-wrap:anywhere]">
      <StationGlyph state={partView(trace, trace.leaf, trace.liveness === "live", (id) => id).glyph} check className="mt-[7px] size-4" />
      {trace.said ? outcome(trace.said) : status}
    </h2>
    {trace.said && <p className="text-[15px]">{status}</p>}
    {goal && <Tldr text={goal} />}
    {notice && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{notice}</p>}
    {given.map((done) => <AnsweredPark key={done.park.claimId} given={done} />)}
    {open.map((park) => <WaitingCard key={park.claimId} park={park} part={park.identifier === trace.issue.identifier ? undefined : park.title} {...parkCard(park)} running={running} report={setNotice}>
      {owner && park.questions.length > 0 && !parkCard(park).passive && <ParkAnswer park={park} stale={stale} onAnswered={(answers) => setGiven((old) => [...old, { park, answers }])} />}
    </WaitingCard>)}
    <BacklogTriage trace={trace} />
    <AskAnswer trace={trace} />
  </section>;
}
