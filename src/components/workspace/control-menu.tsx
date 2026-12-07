"use client";

import { ChevronDown, Pause, Play, Power } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Switch } from "@/components/ui/switch";
import type { Stage } from "@/contract/dispatch";
import {
  inlineError,
  useConnections,
  useHydrated,
  useLayoutWork,
  useSession,
  useSetStagePaused,
  useStageWritePending,
  useWakeOllama,
  type Connection,
  type Work,
} from "@/lib/api";
import { CONNECTION_WINDOWS, formatQuotaReset } from "@/lib/domain/connection-view";
import { runningAsks, teamHalted, teamTrouble } from "@/lib/domain/work-view";
import { useSingleFlight } from "@/lib/use-single-flight";
import { cn } from "@/lib/utils";

const STAGES: { stage: Stage; label: string; hint: string }[] = [
  { stage: "plan", label: "Plan", hint: "Turns asks into work graphs" },
  { stage: "build", label: "Build", hint: "Writes one leaf PR per worktree" },
  { stage: "verify", label: "Verify", hint: "Checks real entry point + bad input" },
  { stage: "merge", label: "Merge", hint: "Lands verified work autonomously" },
  { stage: "answer", label: "Answer", hint: "Cited answers with no PR" },
];

const PROVIDERS: Record<Connection["provider"], string> = {
  claude: "Claude",
  codex: "Codex",
  antigravity: "Antigravity",
  ollama: "Ollama",
};

const USAGE_DASHBOARDS: Partial<Record<Connection["provider"], string>> = {
  claude: "https://claude.ai/settings/usage",
  codex: "https://chatgpt.com/codex/settings/usage",
};

const CONNECTION_LABELS: Record<Connection["state"], { label: string; dot: string }> = {
  connected: { label: "Connected", dot: "bg-status-done" },
  limit_reached: { label: "Limit reached", dot: "bg-amber-500" },
  signed_out: { label: "Signed out", dot: "bg-status-backlog" },
  not_set_up: { label: "Not set up", dot: "bg-status-backlog" },
  error: { label: "Error", dot: "bg-destructive" },
};

function pillSummary(work: Work | undefined, now: number) {
  if (!work) return { dot: "bg-status-backlog", label: "Connecting…", warn: false, live: false };
  const pausedCount = work.stages.filter((stage) => stage.paused).length;
  const allPaused = work.stages.length > 0 && pausedCount === work.stages.length;
  const running = runningAsks(work).length;
  const halted = teamHalted(work, now);
  const trouble = teamTrouble(work, now);

  if (allPaused || work.pulse === "paused") return { dot: "bg-amber-500", label: "Paused", warn: true, live: false };
  if (halted) return { dot: "bg-amber-500", label: work.pulse === "usage-hold" ? "Usage hold" : "Offline", warn: true, live: false };
  if (pausedCount > 0) return { dot: "bg-amber-500", label: `${pausedCount} paused`, warn: true, live: false };
  if (running > 0) return { dot: "bg-status-done", label: `Working · ${running}`, warn: false, live: true };
  if (trouble) return { dot: "bg-amber-500", label: "Attention", warn: true, live: false };
  return { dot: "bg-status-backlog", label: "Idle", warn: false, live: false };
}

/** One quiet control pill in the top bar: opens a unified popover for team/stage controls and provider quotas. */
export function ControlMenu() {
  const hydrated = useHydrated();
  const work = useLayoutWork();
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<"team" | "providers">("team");
  const workData = hydrated ? work.data : undefined;
  const pill = pillSummary(workData, work.dataUpdatedAt);

  if (!hydrated) return null;

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={`Team control panel: ${pill.label}`}
          className={cn(
            "inline-flex h-8 items-center gap-2 rounded-full border px-3 text-xs font-medium transition-colors hover:bg-muted/80 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
            pill.warn
              ? "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300"
              : "border-border bg-muted/50 text-foreground",
          )}
        >
          <span aria-hidden className={cn("size-2 shrink-0 rounded-full", pill.dot, pill.live && "animate-pulse")} />
          <span>{pill.label}</span>
          <ChevronDown aria-hidden className="size-3 text-muted-foreground" />
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="flex max-h-(--radix-popover-content-available-height) max-w-[calc(100vw-1rem)] flex-col gap-3.5 overflow-y-auto">
        <div role="tablist" aria-label="Control sections" className="grid grid-cols-2 rounded-full border bg-muted/50 p-0.5 text-xs">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "team"}
            onClick={() => setTab("team")}
            className={cn(
              "rounded-full py-1 font-medium transition-colors",
              tab === "team" ? "bg-background text-foreground shadow-xs" : "text-muted-foreground hover:text-foreground",
            )}
          >
            Team & stages
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "providers"}
            onClick={() => setTab("providers")}
            className={cn(
              "rounded-full py-1 font-medium transition-colors",
              tab === "providers" ? "bg-background text-foreground shadow-xs" : "text-muted-foreground hover:text-foreground",
            )}
          >
            Models & quota
          </button>
        </div>
        {open && (tab === "team" ? <TeamControls /> : <ProviderControls />)}
      </PopoverContent>
    </Popover>
  );
}

function TeamControls() {
  const work = useLayoutWork();
  const toggle = useSetStagePaused();
  const writing = useStageWritePending();
  const once = useSingleFlight();
  const session = useSession(true);
  const canWrite = session.data?.role === "owner";
  const stages = work.data?.stages;
  const stale = work.isError || work.failureCount > 0;

  if (!stages?.length) {
    return (
      <p className="text-xs text-muted-foreground">
        {work.isPending ? "Loading team state…" : "Couldn’t load team controls."}
      </p>
    );
  }

  const pausedCount = stages.filter((stage) => stage.paused).length;
  const allPaused = pausedCount === stages.length;
  const running = work.data ? runningAsks(work.data).length : 0;
  const trouble = work.data ? teamTrouble(work.data, work.dataUpdatedAt) : null;
  const Icon = allPaused ? Play : Pause;

  const send = (stage: Stage | undefined, paused: boolean) =>
    once((done) => toggle.mutate({ stage, paused }, { onSettled: done }));

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-3 border-b pb-3">
        <div className="min-w-0">
          <div className="text-[13px] font-semibold">
            {allPaused ? "Team paused" : running > 0 ? `Working on ${running} ${running === 1 ? "ask" : "asks"}` : "Worker ready"}
          </div>
          <div className="truncate text-xs text-muted-foreground">
            {trouble ?? (work.data?.liveness === "live" ? "Worker reporting live" : "Waiting for worker heartbeat")}
          </div>
        </div>
        {canWrite && (
          <Button
            size="sm"
            className="h-8 rounded-full px-3 text-xs"
            disabled={writing || stale}
            onClick={(event) => {
              if (event.detail > 1) return;
              send(undefined, !allPaused);
            }}
          >
            <Icon aria-hidden className="size-3.5" />
            {allPaused ? "Resume" : "Pause all"}
          </Button>
        )}
      </div>

      {toggle.isError && <p role="alert" className="text-xs text-destructive">{inlineError(toggle.error)}</p>}

      <div className="flex flex-col divide-y">
        {STAGES.map(({ stage, label, hint }) => {
          const item = stages.find((candidate) => candidate.name === stage);
          const paused = item?.paused ?? false;
          const active = item?.inFlight ?? 0;
          return (
            <div key={stage} className="flex items-center justify-between gap-3 py-2 first:pt-0 last:pb-0">
              <div className="min-w-0">
                <div className="flex items-center gap-2 text-[13px] font-medium">
                  <span>{label}</span>
                  {!paused && active > 0 && (
                    <span className="rounded-full bg-status-done/15 px-1.5 py-0.5 text-[11px] leading-none font-medium text-status-done">
                      {active} live
                    </span>
                  )}
                </div>
                <p className="truncate text-xs text-muted-foreground">{hint}</p>
              </div>
              <Switch
                aria-label={`${label} stage`}
                checked={!paused}
                disabled={!canWrite || writing || stale}
                onCheckedChange={() => send(stage, !paused)}
              />
            </div>
          );
        })}
      </div>
    </div>
  );
}

function ProviderControls() {
  const session = useSession(true);
  const isOwner = session.data?.role === "owner";
  const connections = useConnections(isOwner);
  const wake = useWakeOllama();

  if (!session.data) return <p className="text-xs text-muted-foreground">Checking access…</p>;
  if (!isOwner) return <p className="text-xs text-muted-foreground">Provider quotas are visible to the owner.</p>;
  if (connections.isPending && !connections.data) return <p className="text-xs text-muted-foreground">Checking providers…</p>;
  if (connections.isError && !connections.data) {
    return (
      <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>Couldn’t load providers.</span>
        <Button variant="outline" size="sm" onClick={() => void connections.refetch()}>Retry</Button>
      </div>
    );
  }

  const list = connections.data ?? [];
  if (!list.length) return <p className="text-xs text-muted-foreground">No providers configured.</p>;

  return (
    <div className="flex flex-col gap-3">
      {list.map((connection) => {
        const meta = CONNECTION_LABELS[connection.state];
        const tightest = connection.windows.reduce<Connection["windows"][number] | null>(
          (worst, candidate) => (!worst || candidate.usedPercent > worst.usedPercent ? candidate : worst),
          null,
        );
        const remaining = tightest ? Math.max(0, Math.min(100, Math.round(100 - tightest.usedPercent))) : null;
        const windowTag = tightest ? (tightest.window === "five_hour" ? "5h" : "weekly") : null;
        const statusText =
          connection.state !== "connected"
            ? remaining !== null ? `${meta.label} · ${remaining}% left (${windowTag})` : meta.label
            : remaining !== null ? `${remaining}% left (${windowTag})` : meta.label;
        return (
          <div key={connection.provider} className="flex flex-col gap-1.5">
            <div className="flex items-center justify-between gap-2 text-[13px]">
              <span className="flex items-center gap-2 font-medium">
                <span aria-hidden className={cn("size-2 rounded-full", meta.dot)} />
                {PROVIDERS[connection.provider]}
              </span>
              <span
                className={cn(
                  "text-right font-mono text-xs tabular-nums",
                  connection.state === "limit_reached" ? "font-medium text-amber-600 dark:text-amber-400" : "text-muted-foreground",
                )}
              >
                {statusText}
              </span>
            </div>
            {remaining !== null && (
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                <div
                  className={cn("h-full rounded-full transition-all", connection.state === "limit_reached" ? "bg-amber-500" : "bg-foreground")}
                  style={{ width: `${remaining}%` }}
                />
              </div>
            )}
            <ProviderResets connection={connection} />
            {connection.detail && <p className="truncate text-xs text-muted-foreground">{connection.detail}</p>}
            {connection.provider === "ollama" && connection.wakeAvailable && connection.state !== "connected" && (
              <div className="flex items-center justify-between gap-2 pt-0.5">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 gap-1.5 rounded-full px-2.5 text-xs"
                  disabled={wake.isPending}
                  onClick={() => wake.mutate()}
                >
                  <Power aria-hidden className="size-3" />
                  {wake.isPending ? "Waking…" : wake.isSuccess ? "Wake sent" : "Wake PC"}
                </Button>
                {wake.isError && <span role="alert" className="truncate text-xs text-destructive">{inlineError(wake.error)}</span>}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}

function ProviderResets({ connection }: { connection: Connection }) {
  const showManualResets = connection.provider !== "ollama" && (connection.state === "connected" || connection.state === "limit_reached");
  if (!connection.windows.length && !showManualResets) return null;

  return (
    <dl className="flex flex-col gap-0.5 text-xs text-muted-foreground">
      {connection.windows.map((window) => {
        const reset = formatQuotaReset(window.resetsAt);
        return (
          <div key={window.window} className="flex justify-between gap-2">
            <dt>{CONNECTION_WINDOWS[window.window]} reset</dt>
            <dd className="text-right tabular-nums">
              {reset ? <time dateTime={window.resetsAt ?? undefined}>{reset}</time> : "Unknown"}
            </dd>
          </div>
        );
      })}
      {showManualResets && (
        <div className="flex justify-between gap-2">
          <dt>Manual resets</dt>
          <dd className="text-right tabular-nums"><ManualResetAvailability connection={connection} /></dd>
        </div>
      )}
    </dl>
  );
}

function ManualResetAvailability({ connection }: { connection: Connection }) {
  const { manualResetsAvailable, provider } = connection;
  if (manualResetsAvailable != null) return `${manualResetsAvailable} available`;
  const dashboard = USAGE_DASHBOARDS[provider];
  if (!dashboard) return "Not reported";

  return (
    <>
      Not reported ·{" "}
      <a href={dashboard} target="_blank" rel="noreferrer" className="text-foreground underline underline-offset-2">
        Check in {PROVIDERS[provider]}
      </a>
    </>
  );
}
