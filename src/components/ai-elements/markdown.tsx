"use client";

import { mermaid } from "@streamdown/mermaid";
import { useTheme } from "next-themes";
import { useMemo } from "react";
import { defaultRehypePlugins, Streamdown, type MermaidErrorComponentProps, type StreamdownProps } from "streamdown";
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

const PLUGINS: StreamdownProps["plugins"] = { mermaid };

/** Only absolute http(s) links keep their address: harden still lets mailto:, blob: and relative paths through. */
const webOnly = (url: string) => (/^https?:\/\//i.test(url) ? url : undefined);

/** Bad mermaid syntax falls back quietly to its source without breaking the thread or adding action buttons. */
function MermaidError({ chart, error }: MermaidErrorComponentProps) {
  return (
    <div data-streamdown="mermaid-error" className="rounded-lg border border-border bg-muted/40 p-3 text-sm text-muted-foreground">
      <p className="font-mono text-xs text-destructive [overflow-wrap:anywhere]">Mermaid diagram error: {error}</p>
      <pre className="mt-2 overflow-x-auto rounded bg-muted p-2 font-mono text-xs text-foreground">{chart}</pre>
    </div>
  );
}

/** Markdown an agent or the planner wrote, rendered inert with Mermaid diagram support. */
export function Markdown({ children, className }: { children: string; className?: string }) {
  const { resolvedTheme } = useTheme();
  const mermaidOptions = useMemo<StreamdownProps["mermaid"]>(() => ({
    config: {
      theme: resolvedTheme === "dark" ? "dark" : "default",
      securityLevel: "strict",
      dompurifyConfig: { FORBID_TAGS: ["img", "image", "iframe", "object", "embed"] },
    },
    errorComponent: MermaidError,
  }), [resolvedTheme]);

  return (
    <Streamdown
      mode="static"
      className={cn("text-[15px] leading-relaxed [overflow-wrap:anywhere]", className)}
      plugins={PLUGINS}
      mermaid={mermaidOptions}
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
