import { Check } from "lucide-react";
import type { LeafState } from "@/lib/api-types";
import { cn } from "@/lib/utils";

type Station = "done" | "moving" | "waiting" | "idle";

const STATION: Record<Station, { label: string; look: string }> = {
  done: { label: "done", look: "bg-foreground" },
  moving: { label: "in progress", look: "border-2 border-foreground bg-[linear-gradient(90deg,var(--foreground)_50%,var(--background)_50%)]" },
  waiting: { label: "waiting for you", look: "bg-waiting ring-3 ring-waiting-halo" },
  idle: { label: "not started", look: "border-2 border-status-backlog bg-background" },
};

const stationOf = (state: LeafState): Station =>
  state === "done" ? "done" : state === "running" ? "moving" : state === "needs-you" ? "waiting" : "idle";

/** A part on the route: ink filled when done (with a check where there is room), a half-filled ink ring while in progress, blue while it waits for you, a grey ring before it starts. Rings are filled with the page colour so a track stops at the station. */
export function StationGlyph({ state, check, className }: { state: LeafState; check?: boolean; className?: string }) {
  return <span aria-hidden className={cn("grid size-2.5 shrink-0 place-items-center rounded-full text-background", STATION[stationOf(state)].look, className)}>
    {check && state === "done" && <Check size={12} strokeWidth={3} />}
  </span>;
}
