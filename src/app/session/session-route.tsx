"use client";

import { useSearchParams } from "next/navigation";
import { Crumbs, PageHeader } from "@/components/layout/page-header";
import { Column, Gone, Pending } from "@/components/layout/page-states";
import { issueHref } from "@/components/workspace/waiting-card";
import { CLAIM, SPAN, SessionView, sessionHref } from "@/components/session/session-view";
import { ApiError, useHydrated, useTrace } from "@/lib/api";
import { isIssueRef } from "@/lib/domain/work-view";
import { runTitle } from "@/lib/domain/route";

/** `/session?issue=REF&run=CLAIM[&session=ID]`: one agent session; with no session named, the run's first. */
export function SessionRoute() {
  const params = useSearchParams();
  const hydrated = useHydrated();
  const [issue, ...extraIssues] = params.getAll("issue");
  const [claim, ...extraRuns] = params.getAll("run");
  const [session, ...extraSessions] = params.getAll("session");
  const valid = issue && isIssueRef(issue) && claim && CLAIM.test(claim)
    && (session === undefined || SPAN.test(session)) && !extraIssues.length && !extraRuns.length && !extraSessions.length;
  if (!valid) return <Gone title="No such agent session" />;
  return hydrated ? <SessionLoader issue={issue} claim={claim} sessionId={session} /> : null;
}

function SessionLoader({ issue, claim, sessionId }: { issue: string; claim: string; sessionId?: string }) {
  const query = useTrace(issue);
  if (query.error instanceof ApiError && query.error.status === 404) return <Gone title={`No ask called ${issue}`} />;
  if (!query.data) return <Pending label={issue} failed={query.isError || query.failureCount > 0} retry={() => void query.refetch()} />;
  const trace = query.data;
  const back = { label: `Back to ${trace.issue.title}`, href: issueHref(issue) };
  const run = trace.runs.find((candidate) => candidate.id === claim);
  if (!run) return <Gone title={`No run ${claim.slice(0, 8)} on ${issue}`} back={back} />;
  const links = { run: (id: string) => sessionHref(issue, id), session: (id: string, session: string) => sessionHref(issue, id, session) };
  return <>
    <PageHeader>
      <Crumbs trail={[{ label: trace.project.name, href: `/projects/${encodeURIComponent(trace.project.key)}` }, { label: trace.issue.title, href: issueHref(issue) }]} current={runTitle(trace.runs, run)} />
    </PageHeader>
    <Column><SessionView trace={trace} run={run} sessionId={sessionId} links={links} /></Column>
  </>;
}

