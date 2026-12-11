"use client";

import { useEffect, useState, type ReactNode } from "react";
import Link from "next/link";
import { Tabs as TabsPrimitive } from "radix-ui";
import { PageHeader } from "@/components/layout/page-header";
import { AskMenu } from "@/components/ask/menu";
import { Conversation } from "@/components/ask/conversation";
import { DetailPane } from "@/components/ask/detail-pane";
import { NowCard } from "@/components/ask/now-card";
import { Progress } from "@/components/ask/progress";
import { WorkPanel } from "@/components/ask/work-panel";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError, useIssue, useTrace, type Trace } from "@/lib/api";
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

const Column = ({ children }: { children: ReactNode }) => (
  <div className="mx-auto flex w-full max-w-(--page-width) flex-col gap-7 px-5 pt-6 pb-14 sm:px-8 sm:pt-12">{children}</div>
);

export function AskPage({ issueRef }: { issueRef: string }) {
  const query = useTrace(issueRef);
  const missing = query.error instanceof ApiError && query.error.status === 404;
  // A deleted ask (here, in another tab or by an agent) must not linger in the pins.
  useEffect(() => { if (missing) forget(issueRef); }, [missing, issueRef]);
  if (!missing && query.data) {
    const stale = query.isError || query.failureCount > 0;
    return <Page key={query.data.issue.id} trace={endStop(stale ? { ...query.data, liveness: "stale" } : query.data)} stale={stale} />;
  }
  const failed = query.isError || query.failureCount > 0 || query.errorUpdateCount > 0;
  return <>
    <PageHeader>{issueRef}</PageHeader>
    <Column>
      {missing ? <>
        <h1 className="text-[28px] leading-[1.15] font-semibold tracking-[-0.025em]">No such ask</h1>
        <p className="text-[15px] text-muted-foreground [overflow-wrap:anywhere]">Nothing is called {issueRef}.</p>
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

const TAB = "pb-2 text-sm font-medium text-muted-foreground hover:text-foreground data-[state=active]:text-foreground";

/** Progress first; the conversation, with its reply box, behind its own tab. It stays mounted so a half-written reply survives a switch. */
function Tabs({ trace }: { trace: Trace }) {
  const comments = useIssue(trace.issue.identifier).data?.comments?.length ?? 0;
  return <TabsPrimitive.Root defaultValue="progress" className="flex flex-col gap-4">
    <TabsPrimitive.List className="flex items-center gap-5 border-b">
      <TabsPrimitive.Trigger value="progress" className={TAB}>Progress</TabsPrimitive.Trigger>
      <TabsPrimitive.Trigger value="conversation" className={TAB}>{comments > 0 ? `Conversation · ${comments}` : "Conversation"}</TabsPrimitive.Trigger>
    </TabsPrimitive.List>
    <TabsPrimitive.Content value="progress"><Progress trace={trace} page={trace.issue.identifier} /></TabsPrimitive.Content>
    <TabsPrimitive.Content value="conversation" forceMount className="data-[state=inactive]:hidden"><Conversation trace={trace} /></TabsPrimitive.Content>
  </TabsPrimitive.Root>;
}

/** The progress and conversation on the left, the work panel on the right. Below 56rem of page width they stack. */
function Page({ trace, stale }: { trace: Trace; stale: boolean }) {
  const { issue, project } = trace;
  const [panel, setPanel] = useState(true);
  const trail = trace.ancestors.map((above) => ({ label: above.title, href: issueHref(above.identifier) }));

  return <DetailPane page={issue.identifier}>
    <PageHeader actions={<div className="flex shrink-0 items-center"><AskMenu trace={trace} /></div>}>
      <nav aria-label="Breadcrumb" className="flex min-w-0 flex-wrap items-baseline gap-x-1.5 gap-y-0.5">
        <Link href={projectHref(project.key)} className="min-w-0 hover:underline [overflow-wrap:anywhere]">
          <span className="sm:hidden">{project.key}</span><span className="hidden sm:inline">{project.name}</span>
        </Link>
        {trail.map((crumb) => <span key={crumb.href} className="inline-flex min-w-0 items-baseline gap-1.5">
          <span aria-hidden>/</span><Link className="max-w-48 truncate hover:underline" href={crumb.href}>{crumb.label}</Link>
        </span>)}
        <span className="inline-flex min-w-0 items-baseline gap-1.5">
          <span aria-hidden>/</span><span aria-current="page" className="max-w-48 truncate font-medium text-foreground">{issue.title}</span>
        </span>
      </nav>
    </PageHeader>
    <div className="@container">
    <div className={cn("mx-auto grid w-full max-w-[1600px] gap-10 px-5 pt-6 pb-14 sm:px-8 sm:pt-12 @4xl:grid-cols-[minmax(0,1fr)_minmax(34rem,40%)]",
      !panel && "max-w-[760px] @4xl:grid-cols-1")}>
      <div className="flex min-w-0 flex-col gap-6">
        {!panel && <Button variant="outline" className="self-end" onClick={() => setPanel(true)}>Show the work</Button>}
        {stale && <p role="status" className="text-sm text-muted-foreground">Showing the last seen state. The request could not refresh.</p>}
        <h1 className="text-[26px] leading-[1.15] font-semibold tracking-[-0.025em] [overflow-wrap:anywhere] sm:text-[32px]">{issue.title}</h1>
        {trace.skill && <p className="-mt-4 text-sm text-muted-foreground">
          {SKILLS[trace.skill.name]} · {trace.skill.forced ? "chosen by you" : "picked by Lattice"}
        </p>}
        <NowCard trace={trace} stale={stale} />
        <Tabs trace={trace} />
      </div>
      {panel && <div className="min-w-0 @4xl:sticky @4xl:top-6 @4xl:self-start"><WorkPanel trace={trace} onHide={() => setPanel(false)} /></div>}
    </div>
    </div>
  </DetailPane>;
}
