import type { ReactNode } from "react";
import { Markdown } from "@/components/ai-elements/markdown";
import type { Trace } from "@/lib/api";
import { planParts, routeColumns } from "@/lib/domain/route";

type Plan = NonNullable<Trace["plan"]>;
type Round = Plan["rounds"][number];

const text = (value: unknown) => (typeof value === "string" && value !== "" ? value : null);

type Chunk = NonNullable<ReturnType<typeof planParts>>["chunks"][number];

/** The parts in the order they run: each wave in turn, blockers before what waits on them. */
function inRunOrder(chunks: Chunk[]): Chunk[] {
  const edges = chunks.flatMap((chunk) => chunk.depends.map((from) => ({ from, to: chunk.id })));
  const byId = new Map(chunks.map((chunk) => [chunk.id, chunk]));
  return routeColumns(chunks.map((chunk) => chunk.id), edges).flat().map((id) => byId.get(id)!);
}

/** The parts, each with what it shows, what it waits on and the files it touches. */
function Parts({ chunks }: { chunks: Chunk[] }) {
  const titles = new Map(chunks.map((chunk) => [chunk.id, chunk.title]));
  return <ol className="flex flex-col gap-2.5">{inRunOrder(chunks).map((chunk) => {
    const after = chunk.depends.map((id) => titles.get(id)).filter((title): title is string => !!title);
    return <li key={chunk.id} className="flex flex-col gap-0.5">
      <span className="font-medium">{chunk.title}</span>
      {chunk.demo && <span>{chunk.demo}</span>}
      {after.length > 0 && <span className="text-[13px] text-muted-foreground">after {after.join(", ")}</span>}
      {chunk.files.length > 0 && <span className="font-mono text-[11px] text-muted-foreground">{chunk.files.join(", ")}</span>}
    </li>;
  })}</ol>;
}

function RoundRow({ round, index }: { round: Round; index: number }) {
  const model = text(round.model);
  const repaired = Array.isArray(round.repaired) ? round.repaired.filter((id): id is string => typeof id === "string") : [];
  const detail = [text(round.family), model].filter(Boolean).join(" · ");
  return <li className="flex flex-col gap-0.5 rounded-xl border px-3 py-2 text-[13px]">
    <span className="flex items-baseline justify-between gap-3">
      <span className="font-medium">Round {typeof round.round === "number" ? round.round : index + 1}: {text(round.verdict) ?? "no verdict"}</span>
      {detail && <span className="min-w-0 truncate font-mono text-[11px] text-muted-foreground">{detail}</span>}
    </span>
    {repaired.length > 0 && <span className="text-muted-foreground [overflow-wrap:anywhere]">Repaired {repaired.join(", ")}</span>}
  </li>;
}

/** The plan in brief: goal, what done means, and what is left out; `order` adds how the parts run. An unreadable plan has none. */
export function PlanBrief({ plan, order: withOrder = false }: { plan: Plan; order?: boolean }) {
  const parts = planParts(plan);
  if (!parts) return null;
  const rows: [string, ReactNode][] = [["Goal", parts.goal]];
  if (parts.doneWhen.length) rows.push(["Done when", <ul key="done-when" className="flex list-disc flex-col gap-1 pl-4">{parts.doneWhen.map((item, index) => <li key={index}>{item}</li>)}</ul>]);
  const n = parts.chunks.length;
  if (withOrder && n) rows.push(n === 1 ? ["Why 1 part", "Small enough to build and check in one go."] : ["Parts", <Parts key="parts" chunks={parts.chunks} />]);
  if (parts.outOfScope.length) rows.push(["Not doing", parts.outOfScope.join(" · ")]);
  return <dl className="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-x-3 gap-y-2.5 text-[14px]">
    {rows.map(([term, value]) => <div key={term} className="contents"><dt className="text-muted-foreground">{term}</dt><dd className="[overflow-wrap:anywhere]">{value}</dd></div>)}
  </dl>;
}

/** The ask's plan: goal, why it has the parts it has, what the critics said, then the whole plan as the planner wrote it. */
export function PlanTab({ trace }: { trace: Trace }) {
  const { plan } = trace;
  if (!plan) return <p className="text-[14px] text-muted-foreground">No plan has been written yet.</p>;
  return <div className="flex flex-col gap-4 text-[14px]">
    {planParts(plan) ? <PlanBrief plan={plan} order /> : <p className="text-muted-foreground">The plan could not be read.</p>}
    {plan.rounds.length > 0 && <section aria-label="Critic rounds" className="flex flex-col gap-2">
      <h3 className="text-xs text-muted-foreground">Critics</h3>
      <ul className="flex flex-col gap-2">{plan.rounds.map((round, index) => <RoundRow key={index} round={round} index={index} />)}</ul>
    </section>}
    <section aria-label="Full plan" className="flex min-w-0 flex-col gap-2 border-t pt-4">
      {plan.prose ? <Markdown className="text-[14px]">{plan.prose}</Markdown> : <p className="text-muted-foreground">Full text not recorded for this plan.</p>}
      {plan.proseCut && <p className="text-[13px] text-muted-foreground">The rest was cut to fit.</p>}
    </section>
  </div>;
}
