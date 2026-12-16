"use client";

import { Markdown } from "@/components/ai-elements/markdown";
import type { OfferedChange } from "@/lib/api-types";

/** The change a reply carries: what changed, made as the reply was stored. `title` names the part when the ask is split. A reply from before
 * changes were made at once may hold one that was never made: it shows only its direction. */
export function ChangeCard({ change, title }: { change: OfferedChange; title?: string }) {
  return <section aria-label="Suggested change" className="mt-3 flex max-w-[60ch] flex-col items-start gap-3 rounded-[20px] border px-5 py-4">
    <div className="flex min-w-0 flex-col gap-0.5 [overflow-wrap:anywhere]">
      {title && <p className="text-sm text-muted-foreground">{title}</p>}
      <Markdown>{change.direction}</Markdown>
    </div>
    {change.appliedAt && <p role="status" className="text-sm text-muted-foreground">Changed</p>}
  </section>;
}
