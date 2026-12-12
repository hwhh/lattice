"use client";

import { useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { inlineError, useAddFolder } from "@/lib/api";
import type { Project } from "@/lib/domain/model";

const lastSegment = (path: string) => path.trim().replace(/\/+$/, "").split("/").pop() ?? "";

const deriveKey = (name: string) =>
  name
    .split(/\s+/)
    .filter(Boolean)
    .map((word) => word[0])
    .join("")
    .replace(/[^A-Za-z0-9]/g, "")
    .toUpperCase()
    .slice(0, 4)
    .padEnd(2, "X");

/** Adds a folder on the machine the API runs on. Name and key follow the path until edited. */
export function AddFolderDialog({ open, onOpenChange, onAdded }: { open: boolean; onOpenChange: (open: boolean) => void; onAdded?: (project: Project) => void }) {
  const addFolder = useAddFolder();
  const [path, setPath] = useState("");
  const [name, setName] = useState<string | null>(null);
  const [key, setKey] = useState<string | null>(null);
  const shownName = name ?? lastSegment(path);
  const shownKey = key ?? (shownName ? deriveKey(shownName) : "");

  const submit = (event: FormEvent) => {
    event.preventDefault();
    addFolder.mutate(
      { path: path.trim(), name: shownName, key: shownKey },
      {
        onSuccess: (project) => {
          onOpenChange(false);
          setPath("");
          setName(null);
          setKey(null);
          onAdded?.(project);
        },
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) addFolder.reset(); onOpenChange(next); }}>
      <DialogContent>
        <form onSubmit={submit} className="grid gap-4">
          <DialogHeader>
            <DialogTitle>Add folder</DialogTitle>
            <DialogDescription>A clone of a GitHub repo, or a folder holding such clones, on the machine Lattice runs on opens here to ask in.</DialogDescription>
          </DialogHeader>
          <div className="grid gap-1.5">
            <Label htmlFor="folder-path">Folder path</Label>
            <Input id="folder-path" value={path} onChange={(e) => setPath(e.target.value)} placeholder="/path/to/your-clone" autoFocus required />
          </div>
          <div className="grid grid-cols-[1fr_7rem] gap-3">
            <div className="grid gap-1.5">
              <Label htmlFor="folder-name">Name</Label>
              <Input id="folder-name" value={shownName} onChange={(e) => setName(e.target.value)} required />
            </div>
            <div className="grid gap-1.5">
              <Label htmlFor="folder-key">Key</Label>
              <Input id="folder-key" value={shownKey} onChange={(e) => setKey(e.target.value.toUpperCase())} maxLength={10} required />
            </div>
          </div>
          {addFolder.error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{inlineError(addFolder.error)}</p>}
          <DialogFooter>
            <Button type="submit" disabled={addFolder.isPending || !path.trim() || !shownName.trim()}>
              Add folder
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
