"use client";

import { defaultRehypePlugins, Streamdown, type StreamdownProps } from "streamdown";
import { cn } from "@/lib/utils";

type Plugins = NonNullable<StreamdownProps["rehypePlugins"]>;

/** Streamdown's own harden plugin, re-armed: its default lets every link and image through. */
const [harden] = defaultRehypePlugins.harden as [Extract<Plugins[number], (...args: never[]) => unknown>, object];

/** Raw HTML is never parsed: it shows as the text it is, so `Promise<void>` outside backticks keeps its words. Images are dropped, so text never fetches from a host. */
const REHYPE: Plugins = [
  defaultRehypePlugins.sanitize,
  defaultRehypePlugins.undoubleClobberPrefix,
  [harden, { allowedLinkPrefixes: ["*"], allowedImagePrefixes: [], linkBlockPolicy: "text-only", imageBlockPolicy: "remove" }],
];

/** Only absolute http(s) links keep their address: harden still lets mailto:, blob: and relative paths through. */
const webOnly = (url: string) => (/^https?:\/\//i.test(url) ? url : undefined);

/** Markdown an agent or the planner wrote, rendered inert. */
export function Markdown({ children, className }: { children: string; className?: string }) {
  return (
    <Streamdown
      mode="static"
      className={cn("text-[15px] leading-relaxed [overflow-wrap:anywhere]", className)}
      rehypePlugins={REHYPE}
      urlTransform={webOnly}
      linkSafety={{ enabled: false }}
      controls={false}
      lineNumbers={false}
    >
      {children}
    </Streamdown>
  );
}
