"use client";

import type { FormEvent } from "react";
import { BOX, FIELD } from "@/components/ask/composer";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { inlineError, useTryAgain } from "@/lib/api";
import { entersSubmit } from "@/lib/enter-submits";
import { draftKey, useDraft } from "@/lib/stored";
import { useOpenIssue } from "@/lib/use-search-param";
import { useSingleFlight } from "@/lib/use-single-flight";

/** In place of the message box on an ask that failed or was stopped: files it again as a new ask, with the owner's words if any, and opens that ask.
 * It keeps the message box's draft, so words typed there before the ask ended are here. */
export function TryAgain({ issueId, issueRef }: { issueId: string; issueRef: string }) {
  const { value: text, keep, send } = useDraft(draftKey(issueId));
  const retry = useTryAgain();
  const once = useSingleFlight();
  const openIssue = useOpenIssue();
  const failure = inlineError(retry.error);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    once((done) => {
      const sending = send();
      retry.mutateAsync({ ref: issueRef, text }, { onSuccess: (issue) => openIssue(issue.identifier), onSettled: done }).catch(sending.failed);
    });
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
        onChange={(event) => keep(event.target.value)}
        onKeyDown={(event) => { if (!event.shiftKey && entersSubmit(event)) submit(event); }}
      />
      <Button type="submit" size="lg" className="rounded-full px-4" disabled={retry.isPending}>Try again</Button>
    </div>
    {failure && <p role="alert" className="px-4 text-sm text-destructive [overflow-wrap:anywhere]">{failure}</p>}
  </form>;
}
