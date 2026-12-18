"use client";

import { Check, ChevronRight } from "lucide-react";
import Link from "next/link";
import type { HTMLAttributes } from "react";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { SidebarMenu, SidebarMenuButton, SidebarMenuItem } from "@/components/ui/sidebar";
import { Skeleton } from "@/components/ui/skeleton";
import { StationGlyph } from "@/components/workspace/route";
import type { AskRow as WorkAsk, LeafState } from "@/lib/api-types";
import { useTrace, type RepoProject, type Work } from "@/lib/api";
import { partGlyph, partHref } from "@/lib/domain/route";
import { askLine, openAsks, projectKeyOf } from "@/lib/domain/work-view";
import { cn } from "@/lib/utils";
import { AskMenu } from "./sidebar-menus";
import { move, savePinnedOrder, useDragReorder, usePinned, type Saved } from "./sidebar-lists";

export const ROW = "h-9 gap-2.5 rounded-[10px] px-2.5";
export const QUIET = "px-2.5 py-1.5 text-[13px] text-muted-foreground";
/** The drop indicator: a quiet line above the row being hovered. */
export const DROP = "data-drop:shadow-[inset_0_2px_0_var(--sidebar-ring)]";

export const issueHref = (identifier: string) => `/issues/${encodeURIComponent(identifier)}`;
export const projectHref = (key: string) => `/projects/${encodeURIComponent(key)}`;

/** An ask as the sidebar shows it. Without a state (known only from this browser's memory) it has no glyph; one that failed or was stopped says so instead. */
export type Row = { identifier: string; title: string; state?: LeafState; ended?: "failed" | "stopped"; line?: string; progress?: string | null; parts?: boolean };

export const rowOf = (ask: WorkAsk): Row => ({
  ...ask,
  parts: !!ask.progress && ask.progress.total > 0,
  line: ask.state === "done" ? "Done" : askLine(ask),
  progress: ask.progress && ask.progress.total > 0 && ask.state !== "done" ? `${ask.progress.done}/${ask.progress.total}` : null,
});

/** A done mark or station glyph for where an ask or part stands; nothing when its state is unknown. */
const Mark = ({ state }: { state?: LeafState }) => state === "done" ? <Check aria-hidden className="size-3.5!" /> : state ? <StationGlyph state={state} /> : null;

/** An ask's parts, fetched only once its row is open. Right-clicks stay here: the ask's own menu is not the parts' menu. */
function AskParts({ identifier, pathname, onNavigate }: { identifier: string; pathname: string; onNavigate: () => void }) {
  const query = useTrace(identifier);
  // A refetch after a failure resets the query to pending: the failure count keeps the row failed, not flickering to loading.
  if (!query.data && (query.isError || query.errorUpdateCount > 0)) return <p role="alert" className={cn(QUIET, "flex flex-wrap items-center gap-2 pl-6")}>
    Couldn’t load parts <Button variant="outline" size="sm" disabled={query.isFetching} onClick={() => void query.refetch()}>Retry</Button>
  </p>;
  if (!query.data) return <Skeleton aria-label="Loading parts" className="my-1 ml-6 h-7" />;
  const trace = query.data;
  return <ul aria-label="Parts" className="ml-4 flex flex-col gap-0.5 border-l pl-1.5" onContextMenu={(event) => event.stopPropagation()}>
    {trace.children.map((part) => {
      const current = pathname.toUpperCase() === issueHref(part.identifier).toUpperCase();
      return <li key={part.identifier}>
        <SidebarMenuButton asChild size="sm" isActive={current} className={cn("h-8 gap-2.5 rounded-[10px] px-2.5 text-[13px]", part.state === "done" && !current && "text-muted-foreground")}>
          <Link href={partHref(identifier, part.identifier)} scroll={false} onNavigate={onNavigate} aria-current={current ? "page" : undefined} title={part.title}>
            <span className="min-w-0 flex-1 truncate">{part.title}</span>
            <Mark state={partGlyph(trace, part)} />
          </Link>
        </SidebarMenuButton>
      </li>;
    })}
  </ul>;
}

/** One ask: a quiet check once done, else the route's station glyph for where it stands. Right-click for its menu; an ask with parts opens onto them, closed at first. */
export function AskRow({ ask, pathname, onNavigate, drag }: { ask: Row; pathname: string; onNavigate: () => void; drag?: HTMLAttributes<HTMLLIElement> }) {
  const pinned = usePinned().some((item) => item.identifier.toUpperCase() === ask.identifier.toUpperCase());
  const current = pathname.toUpperCase() === issueHref(ask.identifier).toUpperCase();
  return (
    <AskMenu ask={ask} pinned={pinned}>
      <SidebarMenuItem {...drag} className={cn(drag && DROP)}>
        <Collapsible>
          <SidebarMenuButton asChild isActive={current} className={cn(ROW, ask.parts && "pr-9", (ask.state === "done" || ask.ended) && !current && "text-muted-foreground")}>
            <Link href={issueHref(ask.identifier)} onNavigate={onNavigate} aria-current={current ? "page" : undefined} title={ask.title}>
              <span className="min-w-0 flex-1 truncate">{ask.title}</span>
              {ask.progress && <span className="shrink-0 font-mono text-[11px] text-muted-foreground tabular-nums">{ask.progress}</span>}
              {ask.ended ? <span className="shrink-0 text-[11px] text-muted-foreground">{ask.ended === "failed" ? "Failed" : "Stopped"}</span> : <Mark state={ask.state} />}
              {ask.line && <span className="sr-only">, {ask.line}</span>}
            </Link>
          </SidebarMenuButton>
          {ask.parts && <>
            <CollapsibleTrigger aria-label={`Show parts of ${ask.title}`}
              className="group absolute top-1.5 right-1.5 grid size-6 place-items-center rounded-md text-muted-foreground outline-hidden hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 focus-visible:ring-sidebar-ring">
              <ChevronRight aria-hidden className="size-4 transition-transform group-data-[state=open]:rotate-90" />
            </CollapsibleTrigger>
            <CollapsibleContent><AskParts identifier={ask.identifier} pathname={pathname} onNavigate={onNavigate} /></CollapsibleContent>
          </>}
        </Collapsible>
      </SidebarMenuItem>
    </AskMenu>
  );
}

type SectionProps = { work: Work; projects: RepoProject[]; pathname: string; onNavigate: () => void };

/** Pinned asks, in the owner's order. */
export function SavedSections({ work, projects, pathname, onNavigate }: SectionProps) {
  const pinned = usePinned();
  const reorder = useDragReorder("pinned", (from, to) => savePinnedOrder(move(pinned.map((ask) => ask.identifier), from, to)));
  const live = new Map([...openAsks(work), ...work.asks.done].map((ask) => [ask.identifier.toUpperCase(), ask]));
  const keys = new Set(projects.map((project) => project.key));
  const rowFor = (saved: Saved): Row => {
    const ask = live.get(saved.identifier.toUpperCase());
    return ask ? rowOf(ask) : saved;
  };
  const pins = pinned.filter((saved) => keys.has(projectKeyOf(saved.identifier)));
  if (!pins.length) return null;
  return (
    <section aria-label="Pinned" className="flex flex-col gap-0.5">
      <h2 className="flex h-8 items-center px-2.5 text-[13px] font-normal text-muted-foreground">Pinned</h2>
      <SidebarMenu className="gap-0.5">
        {pins.map((saved) => <AskRow key={saved.identifier} ask={rowFor(saved)} pathname={pathname} onNavigate={onNavigate} drag={reorder(saved.identifier)} />)}
      </SidebarMenu>
    </section>
  );
}

/** One group of the sidebar: a quiet title over its asks, none at all when it is empty. Blue marks only the group that waits on the owner. */
export function AskGroup({ title, asks, waiting, pathname, onNavigate }: { title: string; asks: Row[]; waiting?: boolean; pathname: string; onNavigate: () => void }) {
  if (!asks.length) return null;
  return (
    <section aria-label={title} className="flex flex-col gap-0.5">
      <h2 className={cn("flex h-8 items-center px-2.5 text-[13px] font-normal text-muted-foreground", waiting && "text-waiting-foreground")}>{title}</h2>
      <SidebarMenu className="gap-0.5">
        {asks.map((ask) => <AskRow key={ask.identifier} ask={ask} pathname={pathname} onNavigate={onNavigate} />)}
      </SidebarMenu>
    </section>
  );
}
