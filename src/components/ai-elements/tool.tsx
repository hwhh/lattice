"use client";

import { ChevronRight, FilePen, FileText, Search, SquareTerminal, Wrench, type LucideIcon } from "lucide-react";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";

export type ToolCall = { name: string; detail?: string };

const ICONS: Record<string, LucideIcon> = { Read: FileText, Grep: Search, Glob: Search, Edit: FilePen, Write: FilePen, Bash: SquareTerminal };

const ROW = "flex min-w-0 items-center gap-2.5 text-[13px] text-muted-foreground";

/** One tool call as a quiet line: its name and the allowlisted detail, like `Read · src/a.ts`. */
export function Tool({ name, detail }: ToolCall) {
  const Icon = Object.hasOwn(ICONS, name) ? ICONS[name] : Wrench;
  return (
    <p className={ROW}>
      <Icon aria-hidden className="size-3.5 shrink-0" />
      <span className="min-w-0 truncate"><span className="text-foreground">{name}</span>{detail && <span className="font-mono text-[12px]"> · {detail}</span>}</span>
    </p>
  );
}

const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** A run of reads and searches folded into one line, open on demand. */
export function ToolGroup({ calls }: { calls: ToolCall[] }) {
  const reads = calls.filter((call) => call.name === "Read").length;
  return (
    <Collapsible className="group/tools flex flex-col gap-2">
      <CollapsibleTrigger className={`${ROW} w-fit rounded-md hover:text-foreground`}>
        <Search aria-hidden className="size-3.5 shrink-0" />
        <span><span className="text-foreground">Explored</span> · {count(reads, "file", "files")} · {count(calls.length - reads, "search", "searches")}</span>
        <ChevronRight aria-hidden className="size-3.5 shrink-0 transition-transform group-data-[state=open]/tools:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent>
        <ul className="flex flex-col gap-1.5 border-l pl-4">
          {calls.map((call, index) => <li key={index}><Tool {...call} /></li>)}
        </ul>
      </CollapsibleContent>
    </Collapsible>
  );
}
