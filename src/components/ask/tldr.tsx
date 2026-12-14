import Link from "next/link";
import { Mark } from "@/components/ask/evidence-tab";
import { MessageResponse } from "@/components/ai-elements/message";
import type { Trace } from "@/lib/api";
import { runHref } from "@/lib/domain/route";
import { mergedPrs } from "@/lib/domain/story";

/** What the check's records prove: how many Done-when rows were met, each with the result the verifier recorded. Work with no current check of its items says so. */
function Proof({ trace }: { trace: Trace }) {
  const { proof, issue } = trace;
  if (!proof) return <p className="text-muted-foreground">Not proven: no current item-by-item check result is on record.</p>;
  const met = proof.criteria.filter((row) => row.state === "met").length;
  return <>
    <p className="flex flex-wrap gap-x-2">
      <span className="font-medium">{proof.state === "failed" ? "The last check failed" : `${met} of ${proof.criteria.length} proven`}</span>
      <Link href={runHref(issue.identifier, issue.identifier, proof.runId)} scroll={false} className="text-muted-foreground underline underline-offset-4 hover:text-foreground">See the check</Link>
    </p>
    {proof.state === "failed" && <p className="[overflow-wrap:anywhere]">{proof.reason ?? "The check did not pass."}</p>}
    {proof.criteria.length > 0 && <ul className="flex flex-col gap-2.5">
      {proof.criteria.map((row) => <li key={row.id} className="flex gap-2.5">
        <Mark state={row.state} />
        <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
          <span className="line-clamp-2">{row.text}</span>
          <span className="line-clamp-2 text-[13px] text-muted-foreground">{row.result ?? "No result was recorded."}</span>
        </span>
      </li>)}
    </ul>}
  </>;
}

/** How a done ask ends: what the team says it did, then what the records show, so a claim never stands without its proof or the lack of it. */
export function Tldr({ trace }: { trace: Trace }) {
  const merged = mergedPrs(trace);
  return <section aria-label="TL;DR" className="flex flex-col gap-4">
    {/* One paragraph per line: a single newline is only a soft break in markdown. */}
    <MessageResponse>{trace.said?.replaceAll("\n", "\n\n") ?? "No summary was written."}</MessageResponse>
    <section aria-label="Proof" className="flex flex-col gap-2.5 text-[14px]">
      <Proof trace={trace} />
      {merged.length > 0 && <p className="text-muted-foreground">Merged in {merged.map(({ number, url }, index) => <span key={number}>
        {index > 0 && ", "}{url ? <a href={url} target="_blank" rel="noreferrer" className="underline underline-offset-4 hover:text-foreground">#{number}</a> : `#${number}`}
      </span>)}</p>}
    </section>
  </section>;
}
