import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

/** A finished conversation, read top to bottom (the AI Elements pattern, without its streaming scroll). */
export function Conversation({ className, ...props }: ComponentProps<"section">) {
  return <section role="log" className={cn("flex flex-col", className)} {...props} />;
}

export function ConversationContent({ className, ...props }: ComponentProps<"div">) {
  return <div className={cn("flex flex-col gap-5", className)} {...props} />;
}

export function ConversationEmptyState({ className, ...props }: ComponentProps<"p">) {
  return <p className={cn("text-[15px] text-muted-foreground", className)} {...props} />;
}
