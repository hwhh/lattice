import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";
import { Markdown } from "./markdown";

/** One turn of a conversation; Lattice's agents only speak as the assistant. */
export function Message({ from, className, ...props }: ComponentProps<"div"> & { from: "user" | "assistant" }) {
  return <div data-from={from} className={cn("flex w-full flex-col gap-1", from === "user" && "items-end", className)} {...props} />;
}

export function MessageContent({ className, ...props }: ComponentProps<"div">) {
  return <div className={cn("min-w-0 max-w-full", className)} {...props} />;
}

/** What the agent said, as sanitised markdown. */
export function MessageResponse({ children }: { children: string }) {
  return <Markdown>{children}</Markdown>;
}
