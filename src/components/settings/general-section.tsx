"use client";

import { RadioGroup } from "radix-ui";
import { useTheme } from "next-themes";
import { Section, Fault } from "@/components/settings/section";
import { Button } from "@/components/ui/button";
import { inlineError, useLogout, useSession } from "@/lib/api";

const THEMES = [
  { id: "light", label: "Light" },
  { id: "dark", label: "Dark" },
  { id: "system", label: "System" },
];

export function GeneralSection() {
  const { theme, setTheme } = useTheme();
  const session = useSession(true);
  const logout = useLogout();
  const role = session.data?.role === "owner" ? "Owner · can change everything here" : "Member";
  return (
    <Section title="General">
      <div className="flex flex-col gap-3">
        <div className="text-sm font-medium">Appearance</div>
        <RadioGroup.Root value={theme ?? ""} onValueChange={setTheme} aria-label="Appearance" className="flex w-fit gap-1 rounded-xl bg-muted p-1">
          {THEMES.map(({ id, label }) => (
            <RadioGroup.Item
              key={id}
              value={id}
              className="min-h-10 rounded-[9px] px-4 text-sm text-muted-foreground transition-colors outline-none focus-visible:ring-3 focus-visible:ring-ring/50 data-[state=checked]:bg-background data-[state=checked]:font-medium data-[state=checked]:text-foreground data-[state=checked]:shadow-sm"
            >
              {label}
            </RadioGroup.Item>
          ))}
        </RadioGroup.Root>
      </div>
      <div className="flex flex-col gap-3">
        <div className="text-sm font-medium">Account</div>
        <div className="flex flex-wrap items-center justify-between gap-4 rounded-[14px] border p-4">
          <div className="flex flex-col gap-0.5">
            <span className="text-sm">{session.data?.role === "owner" && session.data.local ? "Signed in locally" : "Signed in with GitHub"}</span>
            <span className="text-[13px] text-muted-foreground">
              {session.data ? role : session.isError ? "Couldn’t load your account" : "Loading…"}
            </span>
          </div>
          <Button variant="outline" className="h-10 px-4" disabled={logout.isPending} onClick={() => logout.mutate()}>Sign out</Button>
        </div>
        <Fault message={inlineError(logout.error)} />
      </div>
    </Section>
  );
}
