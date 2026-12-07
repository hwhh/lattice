"use client";

import { Pencil, Pin, PinOff, Trash2 } from "lucide-react";
import { usePathname, useRouter } from "next/navigation";
import { useRef, useState, type FormEvent, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { ContextMenu, ContextMenuContent, ContextMenuItem, ContextMenuSeparator, ContextMenuTrigger } from "@/components/ui/context-menu";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { inlineError, useDeleteIssue, useUpdateIssue } from "@/lib/api";
import { useSingleFlight } from "@/lib/use-single-flight";
import { forget, togglePin, type Saved } from "./sidebar-lists";
import { issueHref } from "./waiting-card";

const FAULT = "text-sm text-destructive [overflow-wrap:anywhere]";

/** The menu item that opened a dialog is gone when it closes, so focus goes to the row's own link or button, if it still exists. */
function useRestoreFocus() {
  const trigger = useRef<HTMLElement>(null);
  const content = { onCloseAutoFocus: (event: Event) => { event.preventDefault(); trigger.current?.querySelector<HTMLElement>("a, button")?.focus(); } };
  return { trigger, content };
}

/** One name field. It lives inside the dialog's content, so it starts from `initial` every time the dialog opens. */
function NameForm({ title, initial, missing, error, pending, onSave, onClose }: {
  title: string; initial: string; missing: string; error: string | null; pending: boolean; onSave: (name: string) => void; onClose: () => void;
}) {
  const [name, setName] = useState(initial);
  const [empty, setEmpty] = useState(false);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setEmpty(!name.trim());
    if (name.trim()) onSave(name.trim());
  };
  const message = empty ? missing : error;
  return (
    <form onSubmit={submit} noValidate className="grid gap-4">
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        <DialogDescription className="sr-only">Type a new name, then save.</DialogDescription>
      </DialogHeader>
      <div className="grid gap-1.5">
        <Label htmlFor="sidebar-name">Name</Label>
        <Input id="sidebar-name" autoFocus className="h-10" value={name} aria-invalid={!!message}
          onChange={(event) => { setName(event.target.value); setEmpty(false); }} />
      </div>
      {message && <p role="alert" className={FAULT}>{message}</p>}
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onClose}>Cancel</Button>
        <Button type="submit" disabled={pending}>Save</Button>
      </DialogFooter>
    </form>
  );
}

function ConfirmDelete({ title, description, error, pending, onDelete, onClose }: {
  title: string; description: string; error: string | null; pending: boolean; onDelete: () => void; onClose: () => void;
}) {
  return <>
    <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>{description}</DialogDescription></DialogHeader>
    {error && <p role="alert" className={FAULT}>{error}</p>}
    <DialogFooter>
      <Button variant="outline" onClick={onClose}>Keep it</Button>
      <Button variant="destructive" disabled={pending} onClick={onDelete}>Delete</Button>
    </DialogFooter>
  </>;
}

type Dialogs = "rename" | "delete" | null;

/** Right-click an ask: pin it, rename it, or delete it. */
export function AskMenu({ ask, pinned, children }: { ask: Saved; pinned: boolean; children: ReactNode }) {
  const [dialog, setDialog] = useState<Dialogs>(null);
  const rename = useUpdateIssue({ inlineErrors: true });
  const remove = useDeleteIssue();
  const once = useSingleFlight();
  const router = useRouter();
  const pathname = usePathname();
  const { trigger, content } = useRestoreFocus();
  const close = () => setDialog(null);
  const open = (next: Dialogs) => { rename.reset(); remove.reset(); setDialog(next); };
  const deleted = () => {
    forget(ask.identifier);
    if (pathname.toUpperCase() === issueHref(ask.identifier).toUpperCase()) router.push("/");
    close();
  };
  return <>
    <ContextMenu>
      <ContextMenuTrigger asChild ref={trigger}>{children}</ContextMenuTrigger>
      <ContextMenuContent>
        <ContextMenuItem onSelect={() => togglePin(ask)}>{pinned ? <PinOff aria-hidden /> : <Pin aria-hidden />}{pinned ? "Unpin" : "Pin"}</ContextMenuItem>
        <ContextMenuItem onSelect={() => open("rename")}><Pencil aria-hidden />Rename…</ContextMenuItem>
        <ContextMenuSeparator />
        <ContextMenuItem variant="destructive" onSelect={() => open("delete")}><Trash2 aria-hidden />Delete…</ContextMenuItem>
      </ContextMenuContent>
    </ContextMenu>
    <Dialog open={dialog === "rename"} onOpenChange={(next) => !next && close()}>
      <DialogContent {...content}>
        <NameForm title={`Rename ${ask.identifier}`} initial={ask.title} missing="Give the ask a name." error={inlineError(rename.error)} pending={rename.isPending} onClose={close}
          onSave={(title) => once((done) => rename.mutateAsync({ ref: ask.identifier, title }).then(close, () => undefined).finally(done))} />
      </DialogContent>
    </Dialog>
    <Dialog open={dialog === "delete"} onOpenChange={(next) => !next && close()}>
      <DialogContent {...content}>
        <ConfirmDelete title={`Delete ${ask.title}?`} description="It and its parts are gone for good, and this can’t be undone." error={inlineError(remove.error)} pending={remove.isPending} onClose={close}
          onDelete={() => once((done) => remove.mutateAsync(ask.identifier).then(deleted, () => undefined).finally(done))} />
      </DialogContent>
    </Dialog>
  </>;
}
