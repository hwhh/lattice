"use client";

import { useState, type FormEvent, type RefObject } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { inlineError, useOpenFolder } from "@/lib/api";
import type { Project } from "@/lib/domain/model";

type Props = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** What opened the dialog; it has no trigger of its own to give focus back to. */
  returnFocus: RefObject<HTMLElement | null>;
  onOpened?: (project: Project) => void;
};

/** Opens a folder on the machine the API runs on, by its path alone. */
export function OpenFolderDialog({ open, onOpenChange, returnFocus, onOpened }: Props) {
  const openFolder = useOpenFolder();
  const [path, setPath] = useState("");

  const submit = (event: FormEvent) => {
    event.preventDefault();
    openFolder.mutate(path.trim(), {
      onSuccess: (project) => {
        onOpenChange(false);
        setPath("");
        onOpened?.(project);
      },
    });
  };

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) openFolder.reset(); onOpenChange(next); }}>
      <DialogContent onCloseAutoFocus={(event) => { event.preventDefault(); returnFocus.current?.focus(); }}>
        <form onSubmit={submit} className="grid gap-4">
          <DialogHeader>
            <DialogTitle>Open folder</DialogTitle>
            <DialogDescription>Any folder on the machine Lattice runs on. In a git repository, Lattice reads what is committed. Files in a folder without git are copied when an ask starts; secret-looking names, dependencies and build output are left out.</DialogDescription>
          </DialogHeader>
          <div className="grid gap-1.5">
            <Label htmlFor="folder-path">Folder path</Label>
            <Input id="folder-path" value={path} onChange={(e) => setPath(e.target.value)} placeholder="/path/to/folder" autoFocus required />
          </div>
          {openFolder.error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{inlineError(openFolder.error)}</p>}
          <DialogFooter>
            <Button type="submit" disabled={openFolder.isPending || !path.trim()}>Open folder</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
