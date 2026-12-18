"use client";

import { PanelRightIcon } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { PageHeader } from "@/components/layout/page-header";
import { AskMenu } from "@/components/ask/menu";
import { DetailPane } from "@/components/ask/detail-pane";
import { Thread } from "@/components/ask/thread";
import { WorkPanel } from "@/components/ask/work-panel";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError, useTrace, type Trace } from "@/lib/api";
import { SKILLS, STATUS_LABELS } from "@/lib/domain/model";
import { cn } from "@/lib/utils";
import { projectHref } from "@/components/workspace/sidebar-asks";
import { forget } from "@/components/workspace/sidebar-lists";
import { issueHref } from "@/components/workspace/waiting-card";

/** The API has no canceled leaf: a canceled ask's end stop would read as queued, so it says the ask's status instead. */
function endStop(trace: Trace): Trace {
  if (trace.issue.status !== "canceled") return trace;
  return { ...trace, leaf: { ...trace.leaf, state: "blocked", blockedBy: [], reason: { ...trace.leaf.reason, label: STATUS_LABELS.canceled } } };
}

/** A publish part is no ask: its address leads to the ask it publishes. */
function ToTheAsk({ ask }: { ask: string }) {
  const router = useRouter();
  useEffect(() => router.replace(issueHref(ask)), [router, ask]);
  return <div aria-label="Loading" className="mx-auto w-full max-w-(--page-width) px-5 pt-12 sm:px-8"><Skeleton className="h-10 w-3/4" /></div>;
}

const Column = ({ children }: { children: ReactNode }) => (
  <div className="mx-auto flex w-full max-w-(--page-width) flex-col gap-7 px-5 pt-6 pb-14 sm:px-8 sm:pt-12">{children}</div>
);

export function AskPage({ issueRef }: { issueRef: string }) {
  const query = useTrace(issueRef);
  const missing = query.error instanceof ApiError && query.error.status === 404;
  // A deleted ask (here, in another tab or by an agent) must not linger in the pins.
  useEffect(() => { if (missing) forget(issueRef); }, [missing, issueRef]);
  if (!missing && query.data?.issue.publishFor && query.data.ask) return <ToTheAsk ask={query.data.ask.identifier} />;
  if (!missing && query.data) {
    const stale = query.isError || query.failureCount > 0;
    return <Page key={query.data.issue.id} trace={endStop(stale ? { ...query.data, liveness: "stale" } : query.data)} stale={stale} />;
  }
  const failed = query.isError || query.failureCount > 0 || query.errorUpdateCount > 0;
  return <>
    <PageHeader>Ask</PageHeader>
    <Column>
      {missing ? <>
        <h1 className="text-[28px] leading-[1.15] font-semibold tracking-[-0.025em]">No such ask</h1>
        <p className="text-[15px] text-muted-foreground">It may have been deleted, or the link is wrong.</p>
        <Link href="/" className="w-fit text-[15px] font-medium underline underline-offset-4">Back to your asks</Link>
      </> : failed ? (
        <p role="alert" className="flex flex-wrap items-center gap-3 text-[15px]">
          Couldn’t load this ask.
          <Button variant="outline" onClick={() => query.refetch()}>Retry</Button>
        </p>
      ) : <div aria-label="Loading" className="flex flex-col gap-6"><Skeleton className="h-10 w-3/4" /><Skeleton className="h-32" /></div>}
    </Column>
  </>;
}

/** The conversation on the left, the work panel on the right. Below 56rem of page width they stack. */
function Page({ trace, stale }: { trace: Trace; stale: boolean }) {
  const { issue, project } = trace;
  const [panel, setPanel] = useState(false);
  const trail = trace.ancestors.map((above) => ({ label: above.title, href: issueHref(above.identifier) }));

  return <DetailPane page={issue.identifier}>
    <div className="sticky top-0 z-10 bg-background">
    <PageHeader actions={<div className="flex shrink-0 items-center gap-2">
      {!panel && <>
        <Button variant="outline" size="sm" className="max-sm:hidden" onClick={() => setPanel(true)}>Show the work</Button>
        <Button variant="outline" size="icon-sm" className="sm:hidden" aria-label="Show the work" onClick={() => setPanel(true)}><PanelRightIcon /></Button>
      </>}
      <AskMenu trace={trace} />
    </div>}>
      <nav aria-label="Breadcrumb" className="flex min-w-0 flex-wrap items-baseline gap-x-1.5 gap-y-0.5">
        <Link href={projectHref(project.key)} className="max-w-48 truncate hover:underline">
          {project.name}
        </Link>
        {trail.map((crumb) => <span key={crumb.href} className="inline-flex min-w-0 items-baseline gap-1.5">
          <span aria-hidden>/</span><Link className="max-w-48 truncate hover:underline" href={crumb.href}>{crumb.label}</Link>
        </span>)}
        <span className="inline-flex min-w-0 items-baseline gap-1.5">
          <span aria-hidden>/</span><span aria-current="page" className="max-w-48 truncate font-medium text-foreground">{issue.title}</span>
        </span>
      </nav>
    </PageHeader>
    </div>
    <div className="@container flex flex-1 flex-col">
    <div className={cn("mx-auto grid w-full max-w-[1600px] flex-1 grid-rows-[1fr_auto] gap-x-10 px-5 pt-6 sm:px-8 sm:pt-10 @4xl:grid-cols-[minmax(0,1fr)_minmax(34rem,40%)] @4xl:grid-rows-1",
      !panel && "max-w-[760px] @4xl:grid-cols-1")}>
      <div className="mx-auto flex w-full max-w-[720px] min-w-0 flex-col gap-6">
        {stale && <p role="status" className="text-sm text-muted-foreground">Showing the last seen state. The request could not refresh.</p>}
        <h1 className="text-[22px] leading-[1.2] font-semibold tracking-[-0.02em] [overflow-wrap:anywhere] sm:text-[26px]">{issue.title}</h1>
        {trace.skill && <p className="-mt-4 text-sm text-muted-foreground">
          {SKILLS[trace.skill.name]} · {trace.skill.forced ? "chosen by you" : "picked by Lattice"}
        </p>}
        {issue.pausedAt && <p role="status" className="-mt-4 text-sm font-medium text-amber-600 dark:text-amber-500">Paused. Nothing in this ask runs until it is resumed.</p>}
        <Thread trace={trace} stale={stale} />
      </div>
      {panel && <div className="min-w-0 pb-6 @4xl:sticky @4xl:top-[61px] @4xl:self-start"><WorkPanel trace={trace} onHide={() => setPanel(false)} /></div>}
    </div>
    </div>
  </DetailPane>;
}
