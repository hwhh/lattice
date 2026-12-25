"use client";

import { useId } from "react";
import { QuestionText } from "@/components/issue/question-card";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { answerDraft, answerError, useAnswer, useAnswerRefusal, useParkDraft } from "@/lib/answers";
import type { OpenQuestion, TracePark } from "@/lib/api-types";
import { useSingleFlight } from "@/lib/use-single-flight";
import { cn } from "@/lib/utils";

/** The pick that means "Something else"; a question with no options is always on it. */
const ELSE = -1;

type Body = { index: number; answer: string }[];

/** One open park answered where it is asked, against its own issue and claim. The caller keys it by the claim. */
export function ParkAnswer({ park, stale, onAnswered }: { park: TracePark; stale: boolean; onAnswered: (answers: Body) => void }) {
  const once = useSingleFlight();
  const answer = useAnswer();
  const refusal = useAnswerRefusal(park.identifier, park.claimId);
  const error = answerError(refusal ?? answer.error)?.message;
  const locked = stale || answer.isPending || !!refusal;
  // mutateAsync, not mutate's onSuccess: the refresh that follows an answer removes the park and unmounts this form first.
  const send = (answers: Body) => once((done) =>
    answer.mutateAsync({ ref: park.identifier, claimId: park.claimId, answers }).then(() => onAnswered(answers), () => undefined).finally(done));
  const [question] = park.questions;
  return <div className="flex flex-col gap-3">
    {park.questions.length === 1 && question.options.length > 0
      ? <Choices park={park} locked={locked} onSend={(text) => send([{ index: 0, answer: text }])} />
      : <ParkForm park={park} locked={locked} onSend={send} />}
    {error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{error}</p>}
  </div>;
}

/** Brings a form that opened under the pinned message box above it (`scroll-mb-32`). */
const reveal = (form: HTMLFormElement | null) => form?.scrollIntoView({ block: "nearest" });

/** A single question with options: one click answers. "Something else" opens a box for the owner's own words. */
function Choices({ park, locked, onSend }: { park: TracePark; locked: boolean; onSend: (text: string) => void }) {
  const [{ other = "", open = false }, keep] = useParkDraft(park.identifier, park.claimId);
  const [question] = park.questions;
  const recommended = question.recommendation.trim();
  const pill = "h-9 rounded-full px-4 text-[13px]";
  return <>
    <div className="flex flex-wrap gap-2">
      {question.options.map((option) => <Button key={option} disabled={locked} onClick={() => onSend(option)}
        variant={option === recommended ? "default" : "outline"} className={pill}>
        {option}{option === recommended && " · recommended"}
      </Button>)}
      <Button variant="outline" disabled={locked} aria-expanded={open} onClick={() => keep({ open: !open })} className={pill}>Something else</Button>
    </div>
    {recommended && !question.options.includes(recommended) && <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">Recommended: {recommended}</p>}
    {open && <form ref={reveal} className="flex scroll-mb-32 flex-col gap-2" onSubmit={(event) => { event.preventDefault(); if (!locked && other.trim()) onSend(other.trim()); }}>
      <Textarea aria-label="Your own answer" rows={3} value={other} disabled={locked} placeholder="Describe what should happen" onChange={(event) => keep({ other: event.target.value })} />
      <Button type="submit" disabled={locked || !other.trim()} className="self-end">Send</Button>
    </form>}
  </>;
}

/** Every question of the park, answered together with one submit. A single question with no options is just its box. */
function ParkForm({ park, locked, onSend }: { park: TracePark; locked: boolean; onSend: (answers: Body) => void }) {
  const { questions } = park;
  const [kept, keep] = useParkDraft(park.identifier, park.claimId);
  // The recommended option starts picked; a recommendation that is none of the options picks nothing.
  const picks = questions.map((question, index) => {
    if (!question.options.length) return ELSE;
    const recommended = question.options.indexOf(question.recommendation.trim());
    return kept.picks?.[index] ?? (recommended >= 0 ? recommended : null);
  });
  const texts = questions.map((_, index) => kept.texts?.[index] ?? "");
  const given = questions.map((question, index) => {
    const pick = picks[index];
    return pick === null ? "" : pick === ELSE ? texts[index] : question.options[pick];
  });
  const draft = answerDraft(questions, given);
  return (
    <form className="flex flex-col gap-6" onSubmit={(event) => { event.preventDefault(); if (!locked && draft.canSubmit) onSend(draft.body); }}>
      {questions.map((question, index) => (
        <Question key={index} question={question} bare={questions.length === 1} locked={locked} pick={picks[index]} text={texts[index]}
          onPick={(pick) => keep({ picks: picks.map((value, at) => at === index ? pick : value) })}
          onText={(text) => keep({ texts: texts.map((value, at) => at === index ? text : value) })} />
      ))}
      <Button type="submit" disabled={locked || !draft.canSubmit} className="self-end">{questions.length === 1 ? "Submit" : "Answer and continue"}</Button>
    </form>
  );
}

const rowClass = "flex cursor-pointer items-start gap-3 rounded-xl border border-input bg-background px-4 py-3 has-checked:border-foreground has-checked:ring-1 has-checked:ring-foreground has-disabled:opacity-60";

/** `bare`: the card's headline already is the question, so it is not repeated. */
function Question({ question, bare, locked, pick, text, onPick, onText }: {
  question: OpenQuestion; bare: boolean; locked: boolean; pick: number | null; text: string; onPick: (pick: number) => void; onText: (text: string) => void;
}) {
  const name = useId();
  const recommended = question.recommendation.trim();
  return (
    <fieldset disabled={locked} className="flex min-w-0 flex-col gap-2.5">
      <legend className={cn("mb-2.5 w-full", bare && "sr-only")}>{bare ? question.q : <QuestionText text={question.q} />}</legend>
      {recommended && !question.options.includes(recommended) && <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">Recommended: {recommended}</p>}
      {question.options.map((option, at) => (
        <label key={at} className={rowClass}>
          <input type="radio" name={name} checked={pick === at} onChange={() => onPick(at)} className="mt-1 size-4 shrink-0 accent-foreground" />
          <span className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 font-medium [overflow-wrap:anywhere]">
            {option}
            {option === recommended && <span className="rounded-full bg-waiting-tint px-2.5 py-0.5 text-xs font-medium text-waiting-foreground">Recommended</span>}
          </span>
        </label>
      ))}
      {question.options.length > 0 && (
        <label className={rowClass}>
          <input type="radio" name={name} checked={pick === ELSE} onChange={() => onPick(ELSE)} className="mt-1 size-4 shrink-0 accent-foreground" />
          <span className="font-medium">Something else</span>
        </label>
      )}
      {pick === ELSE && <Textarea aria-label={`Answer to: ${question.q.slice(0, 200)}`} rows={3} value={text}
        placeholder="Describe what should happen" onChange={(event) => onText(event.target.value)} />}
    </fieldset>
  );
}
