"use client";

import Link from "next/link";
import type { ReactNode } from "react";
import { QuestionText } from "@/components/issue/question-card";
import { Button } from "@/components/ui/button";
import { useSendBack, useSession } from "@/lib/api";
import type { DeskGroup, OpenQuestion } from "@/lib/api-types";
import { useSingleFlight } from "@/lib/use-single-flight";

export const issueHref = (identifier: string) => `/issues/${encodeURIComponent(identifier)}`;

/** What waits on the owner: one park, in the words of the next-action projection that the work view's desk and an ask's trace both carry. */
interface Park {
  identifier: string;
  title: string;
  claimId: string;
  step: Pick<DeskGroup, "kind" | "cause" | "hint"> & { action?: string | null };
  questions: Pick<OpenQuestion, "q">[];
}

/** A park on the owner's desk; `part` names the part it belongs to when that is not the page's own ask. Its questions are answered by `children` (the form), or not at all for a member; any other park offers the action it always had, a stuck one none. */
export function WaitingCard({ park, label, part, running, passive, report, children }: {
  park: Park; label: string; part?: string; running: boolean; passive?: boolean; report: (notice: string | null) => void; children?: ReactNode;
}) {
  const { step } = park;
  // A passive park clears by itself: its cause is the headline (its question asks the owner nothing they can answer here), and only a send-back keeps its Retry.
  const asks = !passive;
  const questions = asks ? park.questions : [];
  const action = asks || step.kind === "send-back";
  const head = <><span aria-hidden className="size-2 shrink-0 rounded-full bg-waiting" /><span className="truncate">{label}</span></>;
  const headClass = "flex min-w-0 items-center gap-2 text-[13px] font-medium text-waiting-foreground";
  return (
    <div className="flex flex-col gap-3 rounded-[20px] bg-waiting-tint p-5 sm:gap-4 sm:p-6">
      <div className={headClass}>{head}</div>
      {part && <p className="-mt-1 text-sm text-muted-foreground [overflow-wrap:anywhere]">{part}</p>}
      {/* A lone question is the headline and its only visible copy, read in full; anything else shows the cause, clamped. */}
      {questions.length === 1
        ? <div className="text-lg leading-[1.3] font-semibold tracking-[-0.015em] sm:text-xl [&_[data-question-body]]:text-[length:inherit] [&_[data-question-body]]:leading-[inherit]"><QuestionText text={questions[0].q} /></div>
        : <p className="line-clamp-3 text-lg leading-[1.3] font-semibold tracking-[-0.015em] [overflow-wrap:anywhere] sm:text-xl">{step.cause}</p>}
      <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between sm:gap-4">
        <span className="text-sm text-muted-foreground [overflow-wrap:anywhere]">
          {questions.length ? `${questions.length === 1 ? "One question" : `${questions.length} questions`} for you.${running ? " The rest keeps going." : ""}`
            : !action ? "Lattice picks this up again by itself."
            : step.kind === "stuck" ? `${step.hint} It can be reworded or canceled from the “…” menu on its own page.` : step.hint}
        </span>
        {!questions.length && action && <ParkAction park={park} report={report} />}
      </div>
      {children}
    </div>
  );
}

function CardButton({ children, ...props }: { children: ReactNode; disabled?: boolean; onClick?: () => void }) {
  return <Button asChild={!props.onClick} {...props} className="h-12 w-full px-5 text-base sm:h-10 sm:w-auto sm:text-sm">{children}</Button>;
}

const REFUSED: Record<string, string> = {
  changed: "has changed. Open the ask to see where it stands.",
  "not-eligible": "can’t be retried from here. Open the ask for details.",
};

/** Every park action is an owner write, so a member, or a session not yet known, is offered none. */
function ParkAction({ park, report }: { park: Park; report: (notice: string | null) => void }) {
  const session = useSession(true);
  const once = useSingleFlight();
  const retry = useSendBack();
  const { identifier, title, claimId, step } = park;

  // The promise settles even when the refresh has already removed this card, which a per-call callback would not.
  const send = (write: () => Promise<string | undefined>) => once((done) => {
    report(null);
    write().catch((error: Error) => error.message)
      // Only a refusal writes here: another card's success must not clear this one's notice.
      .then((refusal) => { if (refusal) report(`${title} ${refusal}`); })
      .finally(done);
  });
  const sendBack = () => send(() => retry.mutateAsync([{ id: identifier, claimId }]).then(({ results }) => REFUSED[results[0]?.outcome ?? ""]));

  if (session.data?.role !== "owner") return null;
  if (step.kind === "send-back") return <CardButton disabled={retry.isPending} onClick={sendBack}>{step.action === "Plan again" ? "Plan again" : "Retry"}</CardButton>;
  if (step.kind === "edit") return <CardButton><Link href={`${issueHref(identifier)}?reply=1`}>{step.action ?? "Edit description"}</Link></CardButton>;
  return null;
}
