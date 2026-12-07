"use client";

import { Pause, Play } from "lucide-react";
import { Fault, Section } from "@/components/settings/section";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import type { Stage } from "@/contract/dispatch";
import { inlineError, useLayoutWork, useSetStagePaused, useStageWritePending } from "@/lib/api";
import { useSingleFlight } from "@/lib/use-single-flight";

const STAGES: { stage: Stage; label: string; hint: string }[] = [
  { stage: "plan", label: "Plan", hint: "Turns an ask into steps" },
  { stage: "build", label: "Build", hint: "Writes the change" },
  { stage: "verify", label: "Verify", hint: "Checks the change works" },
  { stage: "merge", label: "Merge", hint: "Lands checked work" },
  { stage: "answer", label: "Answer", hint: "Replies to questions" },
];

// Reads the rail's team read, which stays live while Settings is closed, so the section never opens on an old state.
export function TeamSection() {
  const work = useLayoutWork();
  const toggle = useSetStagePaused();
  const writing = useStageWritePending();
  const once = useSingleFlight();
  const stages = work.data?.stages;
  // With no data yet, every refetch resets the query to pending, so a failure is remembered from its counts instead.
  const failed = work.failureCount > 0 || work.errorUpdateCount > 0;
  // With data in hand the query keeps status "error" until a fetch succeeds, so the cached state may be stale.
  const stale = work.isError || work.failureCount > 0;

  if (!stages?.length) {
    return (
      <Section title="Team">
        {work.isPending && !failed ? <p role="status" className="text-sm text-muted-foreground">Loading the team…</p> : (
          <p role="alert" className="text-sm text-muted-foreground">
            Couldn’t load the team. <Button variant="outline" size="sm" onClick={() => work.refetch()}>Retry</Button>
          </p>
        )}
      </Section>
    );
  }

  const send = (stage: Stage | undefined, paused: boolean) =>
    once((done) => toggle.mutate({ stage, paused }, { onSettled: done }));
  const pausedCount = stages.filter((stage) => stage.paused).length;
  const allPaused = pausedCount === stages.length;
  const headline = allPaused ? "The team is paused" : pausedCount ? "The team is partly paused" : "The team is working";
  const Icon = allPaused ? Play : Pause;
  return (
    <Section title="Team">
      <div className="flex flex-wrap items-center justify-between gap-4 rounded-2xl bg-muted/50 p-5">
        <span role="status" className="text-base font-semibold">{headline}</span>
        <Button className="h-11 px-5" disabled={writing || stale} onClick={(event) => {
          if (event.detail > 1) return;
          send(undefined, !allPaused);
        }}>
          <Icon aria-hidden />{allPaused ? "Resume the team" : "Pause the team"}
        </Button>
      </div>
      {stale && (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn’t refresh the team. <Button variant="outline" size="sm" onClick={() => work.refetch()}>Retry</Button>
        </p>
      )}
      <Fault message={toggle.isError ? inlineError(toggle.error) : null} />
      <div className="flex flex-col">
        <div className="pb-2 text-sm font-medium">Stages</div>
        {STAGES.map(({ stage, label, hint }) => {
          const paused = stages.find((item) => item.name === stage)?.paused ?? false;
          return (
            <div key={stage} className="flex items-center justify-between gap-4 border-b py-3 last:border-b-0">
              <div className="flex flex-col gap-0.5">
                <span className="text-sm">{label}</span>
                <span className="text-[13px] text-muted-foreground">{hint}</span>
              </div>
              <Switch aria-label={label} checked={!paused} disabled={writing || stale} onCheckedChange={() => send(stage, !paused)} />
            </div>
          );
        })}
      </div>
    </Section>
  );
}
