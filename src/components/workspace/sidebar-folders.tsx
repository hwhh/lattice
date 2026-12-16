"use client";

import { ChevronRight, Folder, FolderOpen, SquarePen } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { SidebarMenu, SidebarMenuButton, SidebarMenuItem } from "@/components/ui/sidebar";
import { Skeleton } from "@/components/ui/skeleton";
import { useBoard, type RepoProject, type Work } from "@/lib/api";
import { finishedAsks, openAsks, projectKeyOf } from "@/lib/domain/work-view";
import { folderHint } from "@/lib/folder-hint";
import { cn } from "@/lib/utils";
import { AskRow, QUIET, ROW, projectHref, rowOf, type Row } from "./sidebar-asks";

/** A project's finished asks shown before "Show more". */
const DONE_SHOWN = 5;

type Props = { work: Work; pathname: string; onNavigate: () => void };

/** The project's asks: those open now, its backlog, then its finished asks from its board, which lists them all. Fetched only once the folder is open. */
function FolderAsks({ project, work, pathname, onNavigate }: Props & { project: RepoProject }) {
  const query = useBoard(project.key);
  const [all, setAll] = useState(false);
  // A failed board drops its rows: stale or empty Backlog and Done rows would read as the truth.
  const failed = query.isError || (!query.data && (query.failureCount > 0 || query.errorUpdateCount > 0));
  const board = failed ? undefined : query.data;
  const key = project.key.toUpperCase();
  const mine = openAsks(work).filter((ask) => projectKeyOf(ask.identifier).toUpperCase() === key);
  // The board lists every issue, so an ask has parts when some issue names its id as its parent.
  const parents = new Set((board?.issues ?? []).map((issue) => issue.parentId));
  const asRow = ({ id, identifier, title }: { id: string; identifier: string; title: string }, state?: "done"): Row => ({ identifier, title, state, line: state && "Done", parts: parents.has(id) });
  const needsYou = new Set(mine.filter((ask) => ask.needsOwner).map((ask) => ask.identifier));
  // An ask that needs the owner stays with its glyph among the open ones, whatever its root's status.
  const backlog = (board?.issues ?? []).filter((issue) => issue.parentId === null && issue.status === "backlog" && !issue.parked && !needsYou.has(issue.identifier));
  // A backlog ask the planner has already staged is still waiting to start: it is listed once, under backlog.
  const queued = new Set(backlog.map((issue) => issue.identifier));
  const open = mine.filter((ask) => !queued.has(ask.identifier));
  // The work view and the board poll separately: an ask finished between polls is open in one and done in the other, and is listed as open.
  const openIds = new Set(mine.map((ask) => ask.identifier));
  const done = finishedAsks(board?.issues ?? []).filter((issue) => !openIds.has(issue.identifier));
  // A failed or stopped ask says so in place of a glyph.
  const finishedRow = (issue: (typeof done)[number]): Row => (issue.closed ? { ...asRow(issue), ended: issue.closed } : asRow(issue, "done"));
  const rows: Row[] = [...open.map(rowOf), ...backlog.map((issue) => asRow(issue)), ...done.slice(0, all ? undefined : DONE_SHOWN).map(finishedRow)];
  const loading = !board && !failed;
  return (
    <SidebarMenu className="ml-4 w-auto gap-0.5 border-l pl-1.5">
      {rows.map((ask) => <AskRow key={ask.identifier} ask={ask} pathname={pathname} onNavigate={onNavigate} />)}
      {done.length > DONE_SHOWN && !all && (
        <SidebarMenuItem><Button variant="ghost" size="sm" className="h-8 w-full justify-start px-2.5 text-[13px] font-normal text-muted-foreground" onClick={() => setAll(true)}>Show more</Button></SidebarMenuItem>
      )}
      {loading && <Skeleton aria-label={`Loading ${project.name}`} className="my-1 h-7" />}
      {failed && (
        <p role="alert" className={cn(QUIET, "flex flex-wrap items-center gap-2")}>
          Couldn’t load {project.name} <Button variant="outline" size="sm" disabled={query.isFetching} onClick={() => void query.refetch()}>Retry</Button>
        </p>
      )}
      {!loading && !failed && !rows.length && <p className={QUIET}>No asks yet</p>}
    </SidebarMenu>
  );
}

function ProjectFolder({ project, where, open, onOpenChange, ...props }: Props & { project: RepoProject; where?: string; open: boolean; onOpenChange: (open: boolean) => void }) {
  const Icon = open ? FolderOpen : Folder;
  return (
    <SidebarMenuItem>
      <Collapsible open={open} onOpenChange={onOpenChange}>
        <CollapsibleTrigger asChild>
          <SidebarMenuButton className={cn(ROW, "pr-9")} title={where ? `${project.name}, ${where}` : project.name}>
            <Icon aria-hidden />
            <span className="max-w-full truncate">{project.name}</span>
            {/* Cut at its start: the end of the path is what differs. */}
            <span className="flex min-w-0 flex-1 justify-end overflow-hidden text-xs whitespace-nowrap text-muted-foreground"><span>{where}</span></span>
            <ChevronRight aria-hidden className={cn("size-4 text-muted-foreground transition-transform", open && "rotate-90")} />
          </SidebarMenuButton>
        </CollapsibleTrigger>
        <Link href={projectHref(project.key)} onNavigate={props.onNavigate} aria-label={`New ask in ${project.name}`} title={`New ask in ${project.name}`}
          className="absolute top-1.5 right-1.5 grid size-6 place-items-center rounded-md text-muted-foreground opacity-0 outline-hidden hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-sidebar-ring group-hover/menu-item:opacity-100">
          <SquarePen aria-hidden className="size-3.5" />
        </Link>
        <CollapsibleContent><FolderAsks project={project} {...props} /></CollapsibleContent>
      </Collapsible>
    </SidebarMenuItem>
  );
}

/** One folder per project. The project in the address starts open; the owner's own toggles hold while moving between pages. */
export function ProjectFolders({ projects, current, ...props }: Props & { projects: RepoProject[]; current: string | null }) {
  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  if (!projects.length) return <p className={QUIET}>No folders yet</p>;
  return (
    <section aria-label="Folders" className="flex flex-col gap-0.5">
      <h2 className="flex h-8 items-center px-2.5 text-[13px] font-normal text-muted-foreground">Folders</h2>
      <SidebarMenu className="gap-0.5">
        {projects.map((project) => (
          <ProjectFolder key={project.id} project={project} where={folderHint(project, projects)} open={toggled[project.key] ?? project.key.toUpperCase() === current?.toUpperCase()}
            onOpenChange={(open) => setToggled((was) => ({ ...was, [project.key]: open }))} {...props} />
        ))}
      </SidebarMenu>
    </section>
  );
}
