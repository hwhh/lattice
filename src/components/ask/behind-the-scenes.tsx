"use client";

import { MessageResponse } from "@/components/ai-elements/message";
import { Sessions } from "@/components/ask/progress";
import { sessionsOf } from "@/components/session/session-view";
import { Button } from "@/components/ui/button";
import { ApiError, useTranscript, type Trace } from "@/lib/api";

type Session = NonNullable<Trace["runs"][number]["spans"]>;

/** The plan run while the ask plans, only while it is the ask's latest run (a re-plan not yet claimed has an older plan run
 * followed by the run that sent it back): its sessions in launch order, each with its model and time, and the last thing each said.
 * Only the owner reads what agents say, so anyone else (or a transcript that will not load) sees the sessions alone; a failed
 * read stops the polling, so one that is not a refusal offers Retry. While the read is in error no text shows, not even
 * text kept from before: after a switch to a member the owner's text would stay on screen. */
export function BehindTheScenes({ trace }: { trace: Trace }) {
  const latest = trace.runs.find((entry) => entry.id === trace.latestRunId);
  const run = latest?.stage === "plan" ? latest : undefined;
  const transcript = useTranscript(trace.issue.identifier, run?.id ?? null);
  if (!run || sessionsOf(run.spans).length === 0) return <p className="text-[14px] text-muted-foreground">Waiting for the planner to start.</p>;
  const { error, refetch, isFetching } = transcript;
  const data = error ? undefined : transcript.data;
  const rows = new Map(data?.sessions.map((entry) => [entry.id, entry.rows]));
  const said = (session: Session) => {
    if (!data) return null;
    const kept = rows.get(session.id);
    const text = kept?.findLast((row) => row.kind === "text" && row.text !== "");
    if (text?.kind === "text") return <div className="line-clamp-4 pl-5 text-[13px] text-muted-foreground [overflow-wrap:anywhere]"><MessageResponse>{text.text}</MessageResponse></div>;
    if (kept) return null;  // it only used tools
    return <p className="pl-5 text-[12px] text-muted-foreground">{session.status === "open" ? "Working; nothing said yet." : "No transcript recorded."}</p>;
  };
  return <>
    <Sessions run={run} now={trace.now} said={said} className="-mx-2 gap-2" />
    {error && !(error instanceof ApiError && error.status === 403) && <p role="alert" className="flex flex-wrap items-center gap-3 py-2 text-[13px]">
      Couldn’t load what they said.
      <Button size="sm" variant="outline" disabled={isFetching} onClick={() => void refetch()}>Retry</Button>
    </p>}
  </>;
}
