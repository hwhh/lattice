import { Check, X } from "lucide-react";
import Link from "next/link";
import type { Trace } from "@/lib/api";
import { runHref } from "@/lib/domain/route";
import { outcome } from "@/lib/domain/story";
import { cn } from "@/lib/utils";

type Row = NonNullable<Trace["proof"]>["criteria"][number];

const MARK = { met: "Met", unknown: "Unknown" } as const;

export function Mark({ state }: { state: Row["state"] | "failed" }) {
  return <span aria-label={state === "failed" ? "Failed" : MARK[state]}
    className={cn("mt-0.5 grid size-[18px] shrink-0 place-items-center rounded-full", state === "met" ? "bg-muted text-foreground" : state === "failed" ? "bg-destructive/15 text-destructive" : "border border-dashed text-muted-foreground")}>
    {state === "met" && <Check aria-hidden className="size-3" strokeWidth={3} />}
    {state === "failed" && <X aria-hidden className="size-3" strokeWidth={3} />}
    {state === "unknown" && <span aria-hidden className="text-[10px] leading-none">?</span>}
  </span>;
}

export function Checks({ row, compact = false }: { row: Row; compact?: boolean }) {
  const style = cn("block text-[13px] text-muted-foreground", compact && "line-clamp-2");
  if (!row.scenarios?.length) return <>
    {!compact && row.check && <span className={style}>{row.check}</span>}
    <span className={style}>{row.result ?? "No result was recorded."}</span>
  </>;
  return row.scenarios.map((item, index) => <span className={style} key={index}>
    <span className={cn("font-medium", item.outcome === "fail" && "text-destructive")}>
      {item.scenario === "ordinary" ? "Ordinary" : "Adverse"} {item.case} · {item.outcome}
    </span>
    {!compact && item.check && <> · {item.check}</>}
    {item.result && <> · {item.result}</>}
  </span>);
}

/** The reason a check failed, or its Done-when rows, as the verifier numbered them. */
export function Criteria({ proof }: { proof: NonNullable<Trace["proof"]> }) {
  return <>
    {proof.state === "failed" && <p className="flex gap-2.5"><Mark state="failed" /><span className="[overflow-wrap:anywhere]">{proof.reason ?? "The check did not pass."}</span></p>}
    {proof.criteria.map((row) => <p key={row.id} className="flex gap-2.5">
      <Mark state={row.state} />
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{row.text}
        <Checks row={row} />
      </span>
      <span className="shrink-0 font-mono text-[11px] text-muted-foreground">{row.id}</span>
    </p>)}
  </>;
}

/** How the ask's own current check bears out its Done when, row for row as the verifier numbered it, then the pull requests. */
export function EvidenceTab({ trace, page }: { trace: Trace; page: string }) {
  const { proof, prs } = trace;
  const verify = trace.runs.findLast((run) => run.stage === "verify" && run.state !== "active");
  const passed = verify?.state === "completed" && verify.view.class === "progress";
  return <div className="flex flex-col gap-5 text-[14px]">
    <section aria-label="Done when" className="flex flex-col gap-2.5">
      <h3 className="text-xs text-muted-foreground">
        {!proof ? "Done when" : proof.state === "failed" ? "Done when · the check failed" : `Done when · ${proof.criteria.filter((row) => row.state === "met").length} of ${proof.criteria.length} met`}
      </h3>
      {!proof && !verify && <p className="text-muted-foreground">No check is recorded.</p>}
      {!proof && verify && <div className="flex flex-col gap-1 text-muted-foreground">
        <p>No current check result.</p>
        {verify.said && <p className="text-[12px] [overflow-wrap:anywhere]">{passed ? "Last check" : "Last check (did not pass)"}: {outcome(verify.said)}</p>}
        <Link href={runHref(page, trace.issue.identifier, verify.id)} scroll={false} className="w-fit underline underline-offset-2 hover:text-foreground">See the last check</Link>
      </div>}
      {proof && <Criteria proof={proof} />}
    </section>
    <section aria-label="Pull requests" className="flex flex-col gap-2">
      <h3 className="text-xs text-muted-foreground">Pull requests</h3>
      {prs.length === 0 ? <p className="text-muted-foreground">No pull request yet.</p> : <div className="flex flex-wrap gap-1.5">
        {prs.map((pr) => pr.url
          ? <a key={pr.number} href={pr.url} target="_blank" rel="noreferrer" className="rounded-md bg-muted px-2 py-0.5 font-mono text-xs hover:bg-accent">#{pr.number}</a>
          : <span key={pr.number} className="rounded-md bg-muted px-2 py-0.5 font-mono text-xs">#{pr.number}</span>)}
      </div>}
    </section>
  </div>;
}
