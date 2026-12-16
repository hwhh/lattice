"use client";

import { useState, type FormEvent } from "react";
import { BOX, FIELD } from "@/components/ask/composer";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { inlineError, useTryAgain } from "@/lib/api";
import { entersSubmit } from "@/lib/enter-submits";
import { useOpenIssue } from "@/lib/use-search-param";
import { useSingleFlight } from "@/lib/use-single-flight";

/** In place of the message box on an ask that failed or was stopped: files it again as a new ask, with the owner's words if any, and opens that ask. */
export function TryAgain({ issueRef }: { issueRef: string }) {
  const [text, setText] = useState("");
  const retry = useTryAgain();
  const once = useSingleFlight();
  const openIssue = useOpenIssue();
  const failure = inlineError(retry.error);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    once((done) => retry.mutate({ ref: issueRef, text }, { onSuccess: (issue) => openIssue(issue.identifier), onSettled: done }));
  };

  return <form onSubmit={submit} aria-label="Try again" className="flex flex-col gap-2">
    <div className={BOX}>
      <Textarea
        aria-label="What to do differently"
        rows={1}
        value={text}
        readOnly={retry.isPending}
        placeholder="Add a note (optional)"
        className={FIELD}
        onChange={(event) => setText(event.target.value)}
        onKeyDown={(event) => { if (!event.shiftKey && entersSubmit(event)) submit(event); }}
      />
      <Button type="submit" size="lg" className="rounded-full px-4" disabled={retry.isPending}>Try again</Button>
    </div>
    {failure && <p role="alert" className="px-4 text-sm text-destructive [overflow-wrap:anywhere]">{failure}</p>}
  </form>;
}
