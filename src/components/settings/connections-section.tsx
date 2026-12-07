"use client";

import { Power } from "lucide-react";
import { Section } from "@/components/settings/section";
import { Button } from "@/components/ui/button";
import { inlineError, useConnections, useSession, useWakeOllama, type Connection, type ConnectionWindow } from "@/lib/api";
import { CONNECTION_WINDOWS, formatQuotaReset } from "@/lib/domain/connection-view";
import { cn } from "@/lib/utils";

const PROVIDERS: Record<Connection["provider"], string> = {
  claude: "Claude",
  codex: "Codex",
  antigravity: "Antigravity",
  ollama: "Ollama",
};
const STATES: Record<Connection["state"], { label: string; dot: string }> = {
  connected: { label: "Connected", dot: "bg-status-done" },
  limit_reached: { label: "Limit reached", dot: "bg-amber-500" },
  signed_out: { label: "Signed out", dot: "bg-status-backlog" },
  not_set_up: { label: "Not set up", dot: "bg-status-backlog" },
  error: { label: "Couldn’t check", dot: "bg-destructive" },
};
const HINT = "The accounts the team works through.";

const planLine = (plan: string) => `${plan.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase())} plan`;
const clock = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

export function ConnectionsSection() {
  const session = useSession(true);
  if (session.data?.role !== "owner") {
    return (
      <Section title="Connections">
        <p className="text-sm text-muted-foreground">{session.data ? "Only the owner sees connections." : session.isError ? "Couldn’t load your account." : "Loading…"}</p>
      </Section>
    );
  }
  return <Connections />;
}

function Connections() {
  const connections = useConnections(true);
  const checking = connections.isFetching;
  const again = (
    <Button variant="outline" className="h-10 rounded-full px-4" disabled={checking} onClick={() => connections.refetch()}>
      {checking ? "Checking…" : "Check again"}
    </Button>
  );
  return (
    <Section title="Connections" hint={HINT} action={again}>
      {connections.isError ? (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn’t check connections. <Button variant="outline" size="sm" disabled={checking} onClick={() => connections.refetch()}>Retry</Button>
        </p>
      ) : !connections.data ? <p role="status" className="text-sm text-muted-foreground">Checking connections…</p> : (
        <ul className="flex flex-col gap-4">
          {connections.data.map((connection) => <Card key={connection.provider} connection={connection} />)}
        </ul>
      )}
    </Section>
  );
}

function Card({ connection }: { connection: Connection }) {
  const state = STATES[connection.state];
  const wake = useWakeOllama();
  const canWake = connection.provider === "ollama" && connection.wakeAvailable && connection.state !== "connected";
  return (
    <li className="flex flex-col gap-4 rounded-2xl border p-5">
      <div className="flex items-start justify-between gap-3">
        <div className="flex flex-col gap-0.5">
          <span className="text-[15px] font-semibold">{PROVIDERS[connection.provider]}</span>
          <span className="flex items-center gap-1.5 text-[13px]">
            <span aria-hidden className={cn("size-2 shrink-0 rounded-full", state.dot)} />{state.label}
          </span>
        </div>
        {canWake && (
          <Button variant="outline" size="sm" className="gap-1.5 rounded-full" disabled={wake.isPending} onClick={() => wake.mutate()}>
            <Power aria-hidden className="size-3.5" />
            {wake.isPending ? "Waking…" : wake.isSuccess ? "Wake sent" : "Wake PC"}
          </Button>
        )}
      </div>
      {connection.plan && <p className="text-sm">{planLine(connection.plan)}</p>}
      {connection.detail && <p className="text-sm text-muted-foreground">{connection.detail}</p>}
      {wake.isError && <p role="alert" className="text-xs text-destructive">{inlineError(wake.error)}</p>}
      {connection.windows.map((usage) => <Usage key={usage.window} usage={usage} />)}
      <span className="text-xs text-muted-foreground">Checked {clock(connection.checkedAt)}</span>
    </li>
  );
}

function Usage({ usage }: { usage: ConnectionWindow }) {
  const label = CONNECTION_WINDOWS[usage.window];
  const reset = formatQuotaReset(usage.resetsAt);
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex justify-between gap-3 text-[13px]">
        <span>{label}</span>
        <span className="text-muted-foreground">{usage.usedPercent}% used</span>
      </div>
      <div role="img" aria-label={`${label}: ${usage.usedPercent}% used`} className="h-2 overflow-hidden rounded-full bg-muted">
        <div className="h-2 rounded-full bg-primary" style={{ width: `${Math.min(usage.usedPercent, 100)}%` }} />
      </div>
      <span className="text-xs text-muted-foreground">{reset ? <>Resets <time dateTime={usage.resetsAt ?? undefined}>{reset}</time></> : "Reset unknown"}</span>
    </div>
  );
}
