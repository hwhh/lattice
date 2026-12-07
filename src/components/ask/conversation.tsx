"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { inlineError, useAddComment, useIssue, type Trace } from "@/lib/api";
import { cn } from "@/lib/utils";

function Message({ who, when, body }: { who: string; when?: string; body: string }) {
  return <div className="flex gap-3">
    <span aria-hidden className={cn("grid size-7 shrink-0 place-items-center rounded-full bg-muted text-[11px] font-semibold uppercase", who === "You" && "bg-foreground text-background")}>{who.slice(0, 2)}</span>
    <div className="min-w-0">
      <p className="text-[13px] text-muted-foreground"><b className="font-medium text-foreground capitalize">{who}</b>{when && ` · ${when}`}</p>
      <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{body}</p>
    </div>
  </div>;
}

/** The ask's words, then the comment thread by time, then the box to add to it. */
export function Conversation({ trace }: { trace: Trace }) {
  const issueRef = trace.issue.identifier;
  const detail = useIssue(issueRef);
  const add = useAddComment();
  const [draft, setDraft] = useState("");
  const err = inlineError(add.error);
  const comments = [...(detail.data?.comments ?? [])].sort((a, b) => a.createdAt.localeCompare(b.createdAt));
  return <section aria-label="Conversation" className="flex flex-col gap-5">
    {trace.words && <Message who="You" body={trace.words} />}
    {detail.isError && <p role="alert" className="text-sm text-destructive">Couldn’t load the comments.</p>}
    {!detail.data && !detail.isError && <Skeleton className="h-16" />}
    {comments.map((item) => <Message key={item.id} who={item.authorRole === "owner" ? "You" : item.authorRole} when={new Date(item.createdAt).toLocaleString()} body={item.body} />)}
    <form
      className="flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (!draft.trim() || add.isPending) return;
        add.mutate({ ref: issueRef, body: draft.trim(), notifyPm: true }, { onSuccess: () => setDraft("") });
      }}
    >
      <Textarea rows={2} value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Message the team" aria-label="Message the team" />
      {err && <p role="alert" className="text-xs text-destructive">{err}</p>}
      <div className="flex justify-end">
        <Button type="submit" size="sm" disabled={!draft.trim() || add.isPending}>Send</Button>
      </div>
    </form>
  </section>;
}
