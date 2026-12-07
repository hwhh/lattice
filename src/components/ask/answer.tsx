"use client";

import Link from "next/link";
import { Button } from "@/components/ui/button";
import { questionAnswers } from "@/lib/answers";
import { useRuns, type Trace } from "@/lib/api";

const answerRun = (trace: Trace) => trace.runs.findLast((run) => run.stage === "answer" && run.state === "completed");

const quiet = "text-[15px] text-muted-foreground";

const Chip = ({ n }: { n: number }) => <span className="inline-block h-[18px] min-w-[18px] rounded-full bg-muted px-1.5 text-center align-[2px] text-[11px] leading-[18px] font-semibold">{n}</span>;

/** An answered question: the answer with its numbered sources, and a way to act on it. */
function Answered({ askRef, answers }: { askRef: string; answers: { answer: string; evidence: string[] }[] }) {
  const first = answers.map((_, i) => answers.slice(0, i).reduce((sum, { evidence }) => sum + evidence.length, 0) + 1);
  const sources = answers.flatMap(({ evidence }) => evidence);
  return <>
    <div className="flex flex-col gap-3.5 text-[17px] leading-relaxed">
      {answers.map(({ answer, evidence }, i) => <p key={i} className="whitespace-pre-wrap [overflow-wrap:anywhere]">
        {answer}{evidence.map((_, j) => <span key={j} className="ml-1"><Chip n={first[i] + j} /></span>)}
      </p>)}
    </div>
    {sources.length > 0 && <section aria-label="Sources">
      <h2 className="mb-2 text-[13px] font-medium text-muted-foreground">Sources</h2>
      <ol>
        {sources.map((cite, i) => <li key={i} className="flex items-baseline gap-4 border-b py-3 text-[15px]"><Chip n={i + 1} /><code className="min-w-0 font-mono text-[13px] [overflow-wrap:anywhere]">{cite}</code></li>)}
      </ol>
    </section>}
    <div><Button asChild variant="outline"><Link href={`/?from=${encodeURIComponent(askRef)}`}>Fix it</Link></Button></div>
  </>;
}

/** What a question ask came back with: its latest answer. Any other ask has none. */
export function AskAnswer({ trace }: { trace: Trace }) {
  const answer = answerRun(trace);
  const history = useRuns(answer ? trace.issue.identifier : null);
  if (!answer) return null;
  const failed = history.isError || history.failureCount > 0;
  const answers = questionAnswers(history.data?.filter((row) => row.id === answer.id));
  return <section aria-label="Answer" className="grid min-w-0 gap-6">
    {failed && <p role="status" className={quiet}>{history.data ? "Run history could not refresh. Showing the last record." : "Could not load run history."}</p>}
    {answers ? <Answered askRef={trace.issue.identifier} answers={answers}/>
      : !failed && <p role="status" className={quiet}>{history.data ? "No answer was recorded." : "Loading answer…"}</p>}
  </section>;
}
