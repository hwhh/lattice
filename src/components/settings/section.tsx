import type { ReactNode } from "react";

/** A settings section's frame: a heading, then its parts. */
export function Section({ title, hint, action, children }: { title: string; hint?: string; action?: ReactNode; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-6">
      <div className="flex items-center justify-between gap-4 pr-10">
        <div className="flex flex-col gap-1">
          <h3 className="text-xl font-semibold">{title}</h3>
          {hint && <p className="text-[13px] text-muted-foreground">{hint}</p>}
        </div>
        {action}
      </div>
      {children}
    </section>
  );
}

export const Fault = ({ message }: { message: string | null }) =>
  message && <p role="alert" className="text-sm text-destructive">{message}</p>;
