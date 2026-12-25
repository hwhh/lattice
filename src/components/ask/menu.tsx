"use client";

import { useRef, useState } from "react";
import { MoreHorizontal } from "lucide-react";
import { Pictures } from "@/components/issue/pictures";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Textarea } from "@/components/ui/textarea";
import { inlineError, useSession, useUpdateIssue, type Trace } from "@/lib/api";
import { isResolvedStatus } from "@/lib/domain/model";
import { opensEditor } from "@/lib/domain/reasons";
import { askTitle } from "@/lib/domain/work-view";
import { useSearchParam } from "@/lib/use-search-param";
import { useSingleFlight } from "@/lib/use-single-flight";

type Issue = Trace["issue"];

/** The words as a draft. With `parkClaimId` the save answers that park: the ask returns to the queue in the same write, only if it is still parked by that claim. */
function EditWords({ issue, parkClaimId: livePark, onClose }: { issue: Issue; parkClaimId?: string; onClose: () => void }) {
  // The park the editor opened on: a refresh that brings a newer park cannot be answered with this draft.
  const [parkClaimId] = useState(livePark);
  // The words the editor opened on: a refresh that brings newer words does not turn an untouched draft into an edit.
  const [opened] = useState(issue.description);
  const [draft, setDraft] = useState(opened);
  const [empty, setEmpty] = useState(false);
  const save = useUpdateIssue({ inlineErrors: true });
  // The API's park reply takes only the words, so a reply's new title follows in a write of its own, after the words are saved.
  const retitle = useUpdateIssue();
  const once = useSingleFlight();
  const error = empty ? "Write something first." : inlineError(save.error);
  return <form className="grid gap-4" onSubmit={(event) => {
    event.preventDefault();
    setEmpty(!draft.trim());
    if (!draft.trim()) return;
    if (draft === opened && !parkClaimId) return onClose();
    // mutateAsync, not mutate's onSuccess: a saved reply leaves the park, which can unmount this form before that callback would run.
    const words = draft !== opened && { description: draft };
    const title = askTitle(draft);
    // A title made from the words follows them; one set any other way (a publication's, an agent's) is left alone.
    const titled = draft !== opened && issue.title === askTitle(opened) && title !== issue.title;
    once((done) => (parkClaimId
      ? save.mutateAsync({ ref: issue.id, ...words, status: "todo" as const, parkClaimId }).then(() => { if (titled) retitle.mutate({ ref: issue.id, title }); })
      : save.mutateAsync({ ref: issue.id, ...words, ...(titled && { title }) }))
      .then(onClose, () => undefined) // a refused save is shown inline from `save.error`
      .finally(done));
  }}>
    <DialogHeader><DialogTitle>Edit words</DialogTitle><DialogDescription className="[overflow-wrap:anywhere]">{issue.title}</DialogDescription></DialogHeader>
    <Textarea autoFocus aria-label="Words" aria-invalid={!!error} value={draft} onChange={(event) => { setDraft(event.target.value); setEmpty(false); }} className="max-h-[50dvh] min-h-32 overflow-y-auto" />
    {error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{error}</p>}
    <DialogFooter>
      <Button type="button" variant="outline" onClick={onClose}>Cancel</Button>
      <Button type="submit" disabled={save.isPending}>Save</Button>
    </DialogFooter>
  </form>;
}

function StopAsk({ issue, onClose }: { issue: Issue; onClose: () => void }) {
  const cancel = useUpdateIssue({ inlineErrors: true });
  const once = useSingleFlight();
  const error = inlineError(cancel.error);
  return <>
    <DialogHeader>
      <DialogTitle className="[overflow-wrap:anywhere]">Stop {issue.title}?</DialogTitle>
      <DialogDescription>Lattice stops working on it and the ask is marked canceled.</DialogDescription>
    </DialogHeader>
    {error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{error}</p>}
    <DialogFooter>
      <Button variant="outline" onClick={onClose}>Keep it</Button>
      <Button variant="destructive" disabled={cancel.isPending}
        onClick={() => once((done) => cancel.mutateAsync({ ref: issue.id, status: "canceled" }).then(onClose, () => undefined).finally(done))}>Stop ask</Button>
    </DialogFooter>
  </>;
}

/** Pause or Resume, by the ask's own flag: a paused stage alone does not make an ask resumable. A refused write stays in the open menu. */
function PauseItem({ issue, error, send }: { issue: Issue; error: string | null; send: (paused: boolean) => void }) {
  const paused = !!issue.pausedAt;
  return <>
    <DropdownMenuItem onSelect={(event) => { event.preventDefault(); send(!paused); }}>{paused ? "Resume" : "Pause"}</DropdownMenuItem>
    {error && <p role="alert" className="max-w-56 px-2 py-1.5 text-sm text-destructive [overflow-wrap:anywhere]">{error}</p>}
  </>;
}

/** The owner's ask menu: pause or resume it, reword it, add a picture, or stop it. Each item shows only where the ask allows it. */
export function AskMenu({ trace }: { trace: Trace }) {
  const { issue } = trace;
  const [dialog, setDialog] = useState<"words" | "pictures" | "stop" | null>(null);
  const [replyParam, setReplyParam] = useSearchParam("reply");
  const trigger = useRef<HTMLButtonElement>(null);
  const ownPark = trace.parks.find((park) => park.identifier === issue.identifier);
  const sendBack = !!ownPark && opensEditor(trace.park) && !ownPark.questions.length;
  const unparkedBacklog = issue.status === "backlog" && !ownPark;
  const promote = useUpdateIssue();
  const owner = useSession(true).data?.role === "owner";
  const [open, setOpen] = useState(false);
  const pause = useUpdateIssue({ inlineErrors: true });
  const once = useSingleFlight();
  const send = (paused: boolean) => once((done) => pause.mutateAsync({ ref: issue.id, paused }).then(() => setOpen(false), () => undefined).finally(done));
  const words = dialog === "words" || (replyParam === "1" && sendBack);
  const pictures = issue.origin !== "publication";
  const close = () => {
    setDialog(null);
    if (replyParam !== null) setReplyParam(null);
  };
  // The menu item that opened a dialog is gone when it closes, so focus goes back to the menu button.
  const content = { onCloseAutoFocus: (event: Event) => { event.preventDefault(); trigger.current?.focus(); } };
  // A member only reads; a finished or canceled ask has nothing left to change (a follow-up is a new ask).
  // An open Stop dialog stays on an ask that has just finished, to say why the press was refused.
  if (!owner || (isResolvedStatus(issue.status) && dialog !== "stop")) return null;
  return <>
    <DropdownMenu open={open} onOpenChange={(next) => { setOpen(next); pause.reset(); }}>
      <DropdownMenuTrigger asChild><Button ref={trigger} variant="ghost" size="icon" aria-label="More"><MoreHorizontal aria-hidden /></Button></DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        {issue.parentId === null && <PauseItem issue={issue} error={inlineError(pause.error)} send={send} />}
        {unparkedBacklog && (
          <DropdownMenuItem disabled={promote.isPending} onSelect={() => promote.mutate({ ref: issue.id, status: "todo" })}>
            Queue ask (Move to Todo)
          </DropdownMenuItem>
        )}
        <DropdownMenuItem onSelect={() => setDialog("words")}>Edit words</DropdownMenuItem>
        {pictures && <DropdownMenuItem onSelect={() => setDialog("pictures")}>Add a picture</DropdownMenuItem>}
        <DropdownMenuItem variant="destructive" onSelect={() => setDialog("stop")}>Stop ask</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
    <Dialog open={words} onOpenChange={(open) => !open && close()}>
      <DialogContent {...content} className="sm:max-w-lg"><EditWords issue={issue} parkClaimId={sendBack ? ownPark.claimId : undefined} onClose={close} /></DialogContent>
    </Dialog>
    <Dialog open={dialog === "pictures"} onOpenChange={(open) => !open && close()}>
      <DialogContent {...content} className="max-h-[90dvh] overflow-y-auto">
        <DialogHeader><DialogTitle>Pictures</DialogTitle><DialogDescription>Agents see these the next time they pick the ask up.</DialogDescription></DialogHeader>
        <Pictures issueRef={issue.identifier} editable />
      </DialogContent>
    </Dialog>
    <Dialog open={dialog === "stop"} onOpenChange={(open) => !open && close()}>
      <DialogContent {...content}><StopAsk issue={issue} onClose={close} /></DialogContent>
    </Dialog>
  </>;
}
