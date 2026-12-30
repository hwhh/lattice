"use client";

import { SlidersHorizontal, X } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { ConnectionsSection } from "@/components/settings/connections-section";
import { GeneralSection } from "@/components/settings/general-section";
import { ModelsSection } from "@/components/settings/models-section";
import { PeopleSection } from "@/components/settings/people-section";
import { ProjectsSection } from "@/components/settings/projects-section";
import { TeamSection } from "@/components/settings/team-section";
import { useSession } from "@/lib/api";
import { cn } from "@/lib/utils";

const SECTIONS = [
  { id: "general", label: "General", Section: GeneralSection },
  { id: "team", label: "Team", Section: TeamSection },
  { id: "connections", label: "Connections", Section: ConnectionsSection },
  { id: "projects", label: "Folders", Section: ProjectsSection },
  { id: "people", label: "People", Section: PeopleSection },
  { id: "models", label: "Models", Section: ModelsSection },
];

/** Settings in a centred dialog. Its sections mount only while it is open, so nothing they read is fetched before then. */
export function SettingsDialog() {
  const [id, setId] = useState("general");
  const [open, setOpen] = useState(false);
  const session = useSession(open);
  const local = session.data?.role === "owner" && session.data.local;
  const sections = SECTIONS.filter((section) => section.id !== "people" || (session.data && !local));
  const { Section } = sections.find((section) => section.id === id) ?? SECTIONS[0];
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="ghost" size="icon-sm" aria-label="Settings" className="text-muted-foreground">
          <SlidersHorizontal aria-hidden />
        </Button>
      </DialogTrigger>
      <DialogContent showCloseButton={false} className="flex h-[min(640px,calc(100dvh-2rem))] max-w-[calc(100%-2rem)] flex-col gap-0 overflow-hidden rounded-[20px] bg-background p-0 sm:max-w-[900px] md:flex-row">
        <nav aria-label="Settings sections" className="flex shrink-0 flex-col gap-1 border-b bg-muted/50 p-3 md:w-56 md:border-r md:border-b-0 md:px-3 md:py-6">
          <DialogTitle className="px-3 pt-1 pb-2 text-lg font-semibold md:pb-4">Settings</DialogTitle>
          <DialogDescription className="sr-only">{sections.map((section) => section.label).join(", ")}</DialogDescription>
          <div className="flex flex-wrap gap-1 md:flex-col">
            {sections.map((section) => (
              <button
                key={section.id}
                type="button"
                aria-current={section.id === id ? "true" : undefined}
                onClick={() => setId(section.id)}
                className={cn("min-h-10 rounded-[10px] px-3 text-left text-sm transition-colors hover:bg-muted", section.id === id && "bg-muted font-medium")}
              >
                {section.label}
              </button>
            ))}
          </div>
        </nav>
        <div className="min-h-0 min-w-0 flex-1 overflow-y-auto p-6 md:px-9 md:pt-7 md:pb-9">
          <Section />
        </div>
        <DialogClose asChild>
          <Button variant="ghost" aria-label="Close settings" className="absolute top-2 right-2 size-10 text-muted-foreground">
            <X aria-hidden />
          </Button>
        </DialogClose>
      </DialogContent>
    </Dialog>
  );
}
