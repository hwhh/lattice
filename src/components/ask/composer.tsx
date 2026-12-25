"use client";

import { ArrowUp } from "lucide-react";
import { useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { inlineError, useAddComment, type IssueComment } from "@/lib/api";
import { entersSubmit } from "@/lib/enter-submits";
import { draftKey, useDraft } from "@/lib/stored";
import { useSingleFlight } from "@/lib/use-single-flight";

/** The box's shell and its text field, shared by every box under an ask. */
export const BOX = "flex items-end gap-2 rounded-3xl border bg-background py-1.5 pr-1.5 pl-4 shadow-[0_1px_2px_rgba(13,13,13,0.04),0_12px_32px_rgba(13,13,13,0.06)] has-[textarea:focus-visible]:border-ring";
export const FIELD = "max-h-[30vh] min-h-9 resize-none rounded-none border-0 bg-transparent px-0 py-1.5 shadow-none focus-visible:ring-0 md:text-base dark:bg-transparent";

/** The owner's message box. The draft is kept per ask in this browser until its message is sent. */
export function Composer({ issueId, issueRef, onSent }: { issueId: string; issueRef: string; onSent: (comment: IssueComment) => void }) {
  const { value: draft, keep, send } = useDraft(draftKey(issueId));
  const box = useRef<HTMLTextAreaElement>(null);
  const add = useAddComment();
  const [sending, setSending] = useState(false);
  const once = useSingleFlight();
  const failure = inlineError(add.error);
  const disabled = !draft.trim() || sending;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (disabled) return;
    box.current?.focus(); // the button is about to be disabled, which would drop its focus
    once((done) => {
      setSending(true);
      const free = () => { setSending(false); done(); };
      const sending = send();
      // Cleared and free again as the message is saved, before the views are read again.
      const onSaved = (comment: IssueComment) => {
        sending.sent();
        free();
        onSent(comment);
      };
      add.mutateAsync({ ref: issueRef, body: draft.trim(), onSaved }).catch(() => { sending.failed(); free(); });
    });
  };

  return <form onSubmit={submit} aria-label="Message" className="flex flex-col gap-2">
    <div className={BOX}>
      <Textarea
        ref={box}
        aria-label="Message the team"
        rows={1}
        value={draft}
        readOnly={sending}
        placeholder="Message the team"
        className={FIELD}
        onChange={(event) => keep(event.target.value)}
        onKeyDown={(event) => { if (!event.shiftKey && entersSubmit(event)) submit(event); }}
      />
      <Button type="submit" size="icon-lg" className="rounded-full" aria-label={sending ? "Sending" : "Send"} disabled={disabled}>
        <ArrowUp aria-hidden />
      </Button>
    </div>
    {failure && <p role="alert" className="px-4 text-sm text-destructive [overflow-wrap:anywhere]">{failure}</p>}
  </form>;
}
