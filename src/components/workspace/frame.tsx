"use client";

import { SquarePen, type LucideIcon } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Suspense, useEffect, useState, type CSSProperties, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Sidebar, SidebarInset, SidebarMenu, SidebarMenuButton, SidebarMenuItem, SidebarProvider, useSidebar } from "@/components/ui/sidebar";
import { SettingsDialog } from "@/components/settings/settings-dialog";
import { SignedOut } from "@/components/workspace/signed-out";
import { SidebarResizer, useSidebarWidth } from "@/components/workspace/sidebar-resizer";
import { useHydrated, useLayoutProjects, useLayoutWork, useSignedOut, type Work } from "@/lib/api";
import { decodeKey, openAsks, projectKeyOf, runningAsks, teamHalted, teamTrouble } from "@/lib/domain/work-view";
import { AskGroup, QUIET, ROW, SavedSections, projectHref, rowOf } from "./sidebar-asks";
import { ProjectFolders } from "./sidebar-folders";
import { cn } from "@/lib/utils";

export function WorkspaceFrame({ children }: { children: ReactNode }) {
  const signedOut = useSignedOut();
  const width = useSidebarWidth();
  // While dragging, the sidebar follows the pointer instead of easing after it.
  const [resizing, setResizing] = useState(false);
  useEffect(() => {
    if (!resizing) return;
    // Listened for on the document: when the handle unmounts mid-drag (sidebar closed, window narrowed), the event lands only there.
    const stop = () => setResizing(false);
    document.addEventListener("lostpointercapture", stop);
    return () => document.removeEventListener("lostpointercapture", stop);
  }, [resizing]);
  if (signedOut) return <SignedOut />;
  return (
    <SidebarProvider style={{ "--sidebar-width": `${width}px`, "--page-width": "960px" } as CSSProperties}
      className={cn(resizing && "cursor-col-resize select-none **:data-[slot=sidebar-container]:transition-none **:data-[slot=sidebar-gap]:transition-none")}>
      <Suspense><AskSidebar /></Suspense>
      <SidebarResizer width={width} onResizeStart={() => setResizing(true)} />
      <SidebarInset className="min-w-0">{children}</SidebarInset>
    </SidebarProvider>
  );
}

function AskSidebar() {
  const pathname = usePathname();
  const { setOpenMobile } = useSidebar();
  const close = () => setOpenMobile(false);
  const hydrated = useHydrated();
  const work = useLayoutWork();
  const projects = useLayoutProjects();
  const now = work.dataUpdatedAt;
  // The export is prerendered at "_", and React keeps a prerendered attribute that differs: the address counts only once hydrated.
  const current = hydrated ? projectKeyAt(pathname) : null;
  const workData = hydrated ? work.data : undefined;
  const projectList = hydrated ? projects.data : undefined;
  // With no data yet, every refetch resets a query to pending, so a failure is remembered from its counts instead.
  const missing = [work, projects].filter((query) => !query.data);
  const failed = missing.some((query) => query.failureCount > 0 || query.errorUpdateCount > 0);
  // A refresh that fails over shown data keeps the rows, says so, and stops saying what the team is doing.
  const behind = [work, projects].filter((query) => query.data && query.isError);
  const stale = behind.length > 0;
  const retry = () => [...missing, ...behind].forEach((query) => void query.refetch());

  return (
    <Sidebar>
      <nav aria-label="Workspace" className="flex h-full min-h-0 flex-col gap-6 px-3 py-4 text-sm">
        <SidebarMenu className="gap-0.5">
          <NavRow href={current ? projectHref(current) : "/"} icon={SquarePen} current={pathname === "/" || pathname.startsWith("/projects/")} onNavigate={close}>New ask</NavRow>
        </SidebarMenu>
        <div className="-mx-3 flex min-h-0 flex-1 flex-col gap-6 overflow-y-auto px-3">
          {workData && projectList ? (
            <>
              {stale && (
                <p role="alert" className={cn(QUIET, "flex flex-wrap items-center gap-2")}>
                  Couldn’t refresh. Showing last known asks <Button variant="outline" size="sm" onClick={retry}>Retry</Button>
                </p>
              )}
              <SavedSections work={workData} projects={projectList} pathname={pathname} onNavigate={close} />
              <AskGroup title="Needs you" asks={openAsks(workData).filter((ask) => ask.needsOwner).map(rowOf)} waiting pathname={pathname} onNavigate={close} />
              <ProjectFolders projects={projectList} current={current} work={workData} pathname={pathname} onNavigate={close} />
            </>
          ) : failed ? (
            <p role="alert" className={cn(QUIET, "flex flex-wrap items-center gap-2")}>
              Could not load asks <Button variant="outline" size="sm" onClick={retry}>Retry</Button>
            </p>
          ) : <p role="status" className={QUIET}>Loading asks…</p>}
        </div>
        <div className="flex min-h-9 items-center gap-2.5 pl-2.5 text-[13px] text-muted-foreground">
          {workData && !stale && <TeamLine work={workData} now={now} />}
          <span className="ml-auto"><SettingsDialog /></span>
        </div>
      </nav>
    </Sidebar>
  );
}

function NavRow({ href, icon: Icon, current, onNavigate, children }: { href: string; icon: LucideIcon; current: boolean; onNavigate: () => void; children: ReactNode }) {
  return (
    <SidebarMenuItem>
      <SidebarMenuButton asChild isActive={current} className={ROW}>
        <Link href={href} onNavigate={onNavigate} aria-current={current ? "page" : undefined}>
          <Icon aria-hidden />{typeof children === "string" ? <span>{children}</span> : children}
        </Link>
      </SidebarMenuButton>
    </SidebarMenuItem>
  );
}

/** Counts the running asks unless the whole team is halted; with none running, says why, or that nothing is in progress. */
function TeamLine({ work, now }: { work: Work; now: number }) {
  const running = runningAsks(work).length;
  const working = running > 0 && !teamHalted(work, now);
  const line = working ? `Working on ${running} ${running === 1 ? "ask" : "asks"}` : teamTrouble(work, now) ?? "Nothing in progress";
  return (
    <span role="status" className="flex min-w-0 items-center gap-2.5">
      {working && <span aria-hidden className="size-2 shrink-0 rounded-full bg-status-done" />}
      <span className="min-w-0">{line}</span>
    </span>
  );
}

/** The project key an address is about: a project's page, or an ask's identifier ("LAT-12"). Anywhere else, none. */
function projectKeyAt(pathname: string): string | null {
  const [, page, segment] = pathname.split("/");
  if (!segment || (page !== "projects" && page !== "issues")) return null;
  const name = decodeKey(segment);
  if (name === null) return null;
  return page === "projects" ? name : projectKeyOf(name);
}
