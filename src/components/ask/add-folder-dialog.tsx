"use client";

import { useEffect, useRef, useState, type FormEvent, type RefObject } from "react";
import { ArrowUp, ChevronRight, FolderClosed } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { inlineError, useFolderListing, useOpenFolder } from "@/lib/api";
import type { Project } from "@/lib/domain/model";

type Props = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** What opened the dialog; it has no trigger of its own to give focus back to. */
  returnFocus: RefObject<HTMLElement | null>;
  onOpened?: (project: Project) => void;
};

/** Opens a folder on the machine the API runs on: browse to it from the home folder. */
export function OpenFolderDialog({ open, onOpenChange, returnFocus, onOpened }: Props) {
  const openFolder = useOpenFolder();
  const [trail, setTrail] = useState<string[]>([]); // the folders entered below home; the last is listed, and is what Open opens
  const at = trail.at(-1) ?? null; // null lists home
  const listing = useFolderListing(at, open);
  const pages = listing.data?.pages;
  const here = pages?.[0];
  const list = useRef<HTMLDivElement>(null);
  const moved = useRef(false);
  const before = useRef<number | null>(null); // how many rows there were when Show more was pressed
  const path = at ?? here?.path ?? "";
  const atHome = at === null; // home itself cannot be opened
  const opening = openFolder.isPending;
  const name = path.slice(path.lastIndexOf("/") + 1);

  // A folder tapped into replaces the rows under the finger: focus goes to the list, whose label names the new folder.
  useEffect(() => {
    if (!here || !moved.current) return;
    moved.current = false;
    list.current?.focus();
  }, [here]);

  const go = (to: string[]) => {
    if (opening) return; // moving on would drop what Open is about to answer
    moved.current = true;
    before.current = null;
    openFolder.reset();
    setTrail(to);
  };

  // Show more keeps focus on its button, then moves it to the first row it added.
  const shown = pages?.reduce((n, page) => n + page.folders.length, 0) ?? 0;
  useEffect(() => {
    if (before.current === null || shown <= before.current) return;
    list.current?.querySelectorAll<HTMLElement>("li button")[before.current]?.focus();
    before.current = null;
  }, [shown]);
  const more = () => {
    if (listing.isFetchingNextPage) return;
    before.current = shown;
    void listing.fetchNextPage();
  };

  const close = (next: boolean) => {
    if (!next) {
      openFolder.reset();
      setTrail([]);
    }
    onOpenChange(next);
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (opening) return;
    moved.current = false; // a listing or page still on its way leaves the focus on Open
    before.current = null;
    openFolder.mutate(path, { onSuccess: (project) => { close(false); onOpened?.(project); } });
  };

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto" onOpenAutoFocus={(event) => { event.preventDefault(); list.current?.focus(); }} onCloseAutoFocus={(event) => { event.preventDefault(); returnFocus.current?.focus(); }}>
        <form onSubmit={submit} className="grid min-w-0 gap-4">
          <DialogHeader>
            <DialogTitle>Open folder</DialogTitle>
            <DialogDescription className="sr-only">Choose a folder on the machine Lattice runs on.</DialogDescription>
          </DialogHeader>
          <div className="flex min-w-0 items-center gap-3">
            <Button type="button" variant="outline" className="size-11 aria-disabled:opacity-50" aria-label="Up one folder" aria-disabled={atHome || opening} onClick={() => { if (!atHome) go(trail.slice(0, -1)); }}>
              <ArrowUp aria-hidden />
            </Button>
            <p id="folder-path" className="min-w-0 flex-1 text-sm text-muted-foreground [overflow-wrap:anywhere]">{path}</p>
          </div>
          <div ref={list} tabIndex={-1} role="group" aria-label={here ? `Folders in ${here.path}` : "Folders"} aria-busy={listing.isFetching}
            className="max-h-[40dvh] min-w-0 overflow-y-auto rounded-lg border outline-none">
            {listing.error && !pages ? (
              <p role="alert" className="p-3 text-sm text-destructive [overflow-wrap:anywhere]">
                {inlineError(listing.error)}{" "}
                <Button type="button" variant="outline" size="sm" onClick={() => listing.refetch()}>Retry</Button>
              </p>
            ) : !pages ? (
              <p role="status" className="p-3 text-sm text-muted-foreground">Loading folders…</p>
            ) : (
              <>
                <ul>
                  {pages.flatMap((page) => page.folders).map((folder) => (
                    <li key={folder}>
                      <button type="button" aria-disabled={opening} onClick={() => go([...trail, `${here!.path}/${folder}`])}
                        className="flex min-h-11 w-full items-center gap-2 px-3 py-2 text-left text-sm outline-none hover:bg-muted focus-visible:bg-muted aria-disabled:opacity-50">
                        <FolderClosed aria-hidden className="size-4 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{folder}</span>
                        <ChevronRight aria-hidden className="size-4 shrink-0 text-muted-foreground" />
                      </button>
                    </li>
                  ))}
                </ul>
                {!here!.folders.length && <p role="status" className="p-3 text-sm text-muted-foreground">No folders here</p>}
                {listing.isFetchNextPageError && <p role="alert" className="px-3 pb-1 text-sm text-destructive [overflow-wrap:anywhere]">{inlineError(listing.error)}</p>}
                {listing.hasNextPage && (
                  <Button type="button" variant="ghost" className="h-11 w-full" aria-disabled={listing.isFetchingNextPage} onClick={more}>
                    {listing.isFetchingNextPage ? "Loading…" : listing.isFetchNextPageError ? "Retry" : "Show more"}
                  </Button>
                )}
              </>
            )}
          </div>
          {openFolder.error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{inlineError(openFolder.error)}</p>}
          <DialogFooter className="min-w-0">
            <Button type="submit" className="h-11 min-w-0 max-w-full px-4 aria-disabled:opacity-50" disabled={atHome} aria-disabled={opening}>
              <span className="truncate">{atHome ? "Open folder" : `Open ${name}`}</span>
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
