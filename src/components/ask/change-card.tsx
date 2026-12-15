"use client";

import { useRef, type MouseEvent } from "react";
import { Markdown } from "@/components/ai-elements/markdown";
import { Button } from "@/components/ui/button";
import { ApiError, useMakeChange } from "@/lib/api";
import type { OfferedChange } from "@/lib/api-types";
import { useSingleFlight } from "@/lib/use-single-flight";

/** The server's reasons that speak of its own steps, in the owner's words. */
const REFUSED: Record<string, string> = {
  not_a_part: "This part is no longer in the ask, so it can’t be changed.",
  merging: "This work is being merged, so it can’t be changed right now.",
  not_sendable: "This work is already finished or was split up, so it can’t be changed. File a new ask instead.",
};

const reason = (error: Error) => (error instanceof ApiError && REFUSED[error.code]) || error.message;

/** The change a reply offers: what would change, and the one button that makes it. `title` names the part when the ask is split. */
export function ChangeCard({ issueRef, commentId, change, title, open, stale }: {
  issueRef: string; commentId: string; change: OfferedChange; title?: string; open: boolean; stale: boolean;
}) {
  const make = useMakeChange();
  const once = useSingleFlight();
  const card = useRef<HTMLElement>(null);
  const click = (event: MouseEvent<HTMLButtonElement>) => {
    if (document.activeElement === event.currentTarget) card.current?.focus(); // the button is about to go, which would drop its focus
    once((done) => make.mutateAsync({ ref: issueRef, commentId }).catch(() => undefined).finally(done));
  };
  return <section ref={card} tabIndex={-1} aria-label="Suggested change"
    className="mt-3 flex max-w-[60ch] flex-col items-start gap-3 rounded-[20px] border px-5 py-4 outline-none focus-visible:ring-3 focus-visible:ring-ring/50">
    <div className="flex min-w-0 flex-col gap-0.5 [overflow-wrap:anywhere]">
      {title && <p className="text-sm text-muted-foreground">{title}</p>}
      <Markdown>{change.direction}</Markdown>
    </div>
    {change.appliedAt && <p role="status" className="text-sm text-muted-foreground">Changed</p>}
    {!change.appliedAt && open && <Button size="lg" className="px-4" disabled={stale || make.isPending} onClick={click}>Make the change</Button>}
    {!change.appliedAt && make.error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{reason(make.error)}</p>}
  </section>;
}
