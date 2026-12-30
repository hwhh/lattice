"use client";

import { ArrowUp, ChevronDown, FolderClosed, FolderOpen, Paperclip, X } from "lucide-react";
import Link from "next/link";
import { useCallback, useId, useRef, useState, type FormEvent } from "react";
import { OpenFolderDialog } from "@/components/ask/add-folder-dialog";
import { PageHeader } from "@/components/layout/page-header";
import { Button } from "@/components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Textarea } from "@/components/ui/textarea";
import { issueHref } from "@/components/workspace/waiting-card";
import { MAX_ATTACHMENTS } from "@/contract/attachments";
import { inlineError, useHydrated, useProjects } from "@/lib/api";
import { SKILLS, type SkillName } from "@/lib/domain/model";
import { PICTURE_ACCEPT, takePictures } from "@/lib/picture";
import { entersSubmit } from "@/lib/enter-submits";
import { folderHint } from "@/lib/folder-hint";
import { useOpenIssue } from "@/lib/use-search-param";
import { draftKey, store, useDraftFields, useStored } from "@/lib/stored";
import { useNewAsk, type Pending } from "@/lib/submission";
import { useSingleFlight } from "@/lib/use-single-flight";
import { z } from "zod";

/** The API refuses a longer description (lattice/api/issue_inputs.py); the count shows from COUNT_FROM. */
export const MAX_CHARS = 50_000;
const COUNT_FROM = 45_000;
const number = (n: number) => n.toLocaleString("en-US");

const LAST_PROJECT = "lattice.project";
// One draft for every folder's New ask page: the folder can change while it is written.
const DRAFT = z.object({ text: z.string(), mode: z.string(), folder: z.string() });

const SKILL_HINTS: Record<SkillName, string> = {
  debug: "Find the cause of a bug and fix it",
  answer: "Answer a question from the code",
  audit: "Review a part of the code, with citations",
  refactor: "Restructure code without changing what it does",
  tests: "Add or improve tests",
};
const SKILL_NAMES = Object.keys(SKILLS) as SkillName[];

/** The skills a leading "/word" (no whitespace yet) names by prefix; none for any other text. */
const skillMatches = (text: string): SkillName[] => {
  const token = /^\/(\S*)$/.exec(text)?.[1]?.toLowerCase();
  if (token === undefined) return [];
  return SKILL_NAMES.filter((name) => name.startsWith(token) || SKILLS[name].toLowerCase().startsWith(token));
};

function PicturePreview({ file }: { file: File }) {
  const preview = useCallback((image: HTMLImageElement | null) => {
    if (!image) return;
    const url = URL.createObjectURL(file);
    image.src = url;
    return () => URL.revokeObjectURL(url);
  }, [file]);

  // The file was picked locally and its object URL lives only as long as this preview.
  // eslint-disable-next-line @next/next/no-img-element
  return <img ref={preview} alt={file.name} className="size-14 rounded-lg border object-cover" />;
}

/** `projectKey` is the project page's. */
export function NewAsk({ projectKey }: { projectKey?: string }) {
  return <Composer key={projectKey} projectKey={projectKey} />;
}

function Composer({ projectKey }: { projectKey?: string }) {
  const ask = useNewAsk();
  const id = useId();
  const once = useSingleFlight();
  const openIssue = useOpenIssue();
  const hydrated = useHydrated();
  const projects = useProjects({ enabled: hydrated });
  // The API upper-cases a project reference before it looks it up, so the address may carry any case.
  const wanted = projectKey?.toUpperCase();
  const last = useStored(LAST_PROJECT);
  // A folder picked with nothing written is not worth opening with again: the address and the last ask say where to start.
  const draft = useDraftFields(draftKey("new"), DRAFT, (fields) => !!(fields.text || fields.mode));
  const { text = "", folder: kept = null, mode } = draft.fields;
  const [picked, setPicked] = useState<string | null>(null);
  const chosen = picked ?? (wanted ? null : kept); // an address that names a folder was pressed after the kept one was picked
  const setChosen = (folder: string) => {
    setPicked(folder);
    draft.keep({ folder });
  };
  const [opening, setOpening] = useState(false);
  const [discarding, setDiscarding] = useState<string | null>(null);
  const skill = SKILL_NAMES.find((name) => name === mode) ?? null;
  const [active, setActive] = useState(0);
  const [menuClosed, setMenuClosed] = useState(false);
  const [pictures, setPictures] = useState<{ key: string; file: File }[]>([]);
  const [leftOut, setLeftOut] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const folderButton = useRef<HTMLButtonElement>(null);
  // Until the page has hydrated the projects are unknown, so Send stays disabled and no notice shows.
  const list = hydrated ? projects.data : undefined;
  // A chosen folder missing from the list (deleted since) leaves none, never another one.
  const project =
    chosen !== null
      ? list?.find((candidate) => candidate.id === chosen)
      : // An address that names a folder never falls back to the last-used one: an unknown key starts at the first folder.
        (list?.find((candidate) => (wanted ? candidate.key === wanted : candidate.id === last)) ?? list?.[0]);
  const where = project && list && folderHint(project, list);
  const failure = inlineError(ask.error);
  const tooLong = text.length > MAX_CHARS;
  const disabled = !text.trim() || tooLong || ask.loading || ask.isPending || !project;
  const matches = menuClosed || ask.isPending ? [] : skillMatches(text);
  const highlighted = matches[Math.min(active, matches.length - 1)];

  const pick = (name: SkillName) => {
    draft.keep({ mode: name, text: "" });
  };

  const addPictures = (files: Iterable<File>) => {
    if (ask.isPending) return;
    const { taken, left } = takePictures(files, MAX_ATTACHMENTS - pictures.length);
    const added = taken.map((file) => ({ key: crypto.randomUUID(), file }));
    setPictures((current) => [...current, ...added]);
    setLeftOut(left);
  };

  const retry = (key: Pending) => {
    once((done) => ask.mutate(key, {
      onSuccess: (issue) => {
        if (!text && !mode && !pictures.length && !picked) openIssue(issue.identifier);
      },
      onSettled: done,
    }));
  };

  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    if (disabled || !project) return;
    once((done) => {
      // A box reopened during picture preparation must not offer this send as a fresh draft.
      const sending = draft.send();
      ask.mutate({
        projectId: project.id, text, files: pictures.map((picture) => picture.file), skill,
        failed: sending.failed,
        sent: () => {
          sending.sent();
          setPictures([]);
          setLeftOut(null);
        },
      }, {
        onSuccess: (issue) => {
          store(LAST_PROJECT, issue.projectId);
          openIssue(issue.identifier);
        },
        onSettled: done,
      });
    });
  };

  return (
    <>
      <PageHeader>New ask</PageHeader>
      <OpenFolderDialog open={opening} onOpenChange={setOpening} returnFocus={folderButton} onOpened={(project) => setChosen(project.id)} />
      <div className="mx-auto flex w-full max-w-[880px] flex-col gap-7 px-5 pt-8 pb-12 sm:px-8 sm:pt-[18vh]">
        {ask.data && Array.isArray(ask.variables) && (
          <p role="status" className="text-sm">Delivered. <Link className="underline" href={issueHref(ask.data.identifier)}>Open {ask.data.identifier}</Link></p>
        )}
        {ask.storageFailed && <p role="alert" className="text-sm text-destructive">Couldn’t read pending asks. Check browser storage.</p>}
        {ask.discard.isError && <p role="alert" className="text-sm text-destructive">Couldn’t discard the saved copy.</p>}
        {ask.pending?.map((key) => {
          const [, projectId, submissionId, title] = key;
          const folder = list?.find((candidate) => candidate.id === projectId);
          return (
            <div key={submissionId} className="flex flex-wrap items-center gap-2 text-sm">
              <span className="min-w-40 flex-1 [overflow-wrap:anywhere]">Delivery unconfirmed in {folder?.name ?? "a missing folder"} — {title}</span>
              {discarding === submissionId ? (
                <>
                  <span>Discard this browser copy? Any ask already sent stays in Lattice.</span>
                  <Button type="button" variant="ghost" onClick={() => setDiscarding(null)}>Keep it</Button>
                  <Button type="button" variant="destructive" disabled={ask.discard.isPending}
                    onClick={() => { ask.reset(); ask.discard.mutate(key); }}>Discard copy</Button>
                </>
              ) : (
                <>
                  <Button type="button" variant="ghost" onClick={() => setDiscarding(submissionId)}>Discard…</Button>
                  <Button type="button" variant="outline" disabled={!folder} onClick={() => retry(key)}>Retry send</Button>
                </>
              )}
            </div>
          );
        })}
        {list?.length === 0 ? (
          <div className="flex flex-col items-center gap-4">
            <p role="alert" className="text-center text-[15px] text-muted-foreground">Open a folder to start an ask.</p>
            <Button ref={folderButton} type="button" variant="outline" onClick={() => setOpening(true)}>
              <FolderOpen aria-hidden />
              Open folder…
            </Button>
          </div>
        ) : (
          <>
          <h1 className="text-center text-[28px] leading-[1.15] font-semibold tracking-[-0.025em] sm:text-[34px]">{project ? `What should we build in ${project.name}?` : "What do you want done?"}</h1>
          <form
            onSubmit={submit}
            aria-label="New ask"
            className="flex flex-col gap-3 rounded-3xl border bg-background p-4 shadow-[0_1px_2px_rgba(13,13,13,0.04),0_12px_32px_rgba(13,13,13,0.06)] has-[textarea:focus-visible]:border-ring has-[textarea:focus-visible]:ring-3 has-[textarea:focus-visible]:ring-ring/50"
            onDragOver={(event) => {
              if (event.dataTransfer.types.includes("Files")) event.preventDefault();
            }}
            onDrop={(event) => {
              if (!event.dataTransfer.files.length) return;
              event.preventDefault();
              addPictures(event.dataTransfer.files);
            }}
          >
            <Textarea
              id={id}
              aria-label="Your ask"
              rows={3}
              value={text}
              readOnly={ask.isPending}
              aria-invalid={tooLong}
              aria-describedby={text.length >= COUNT_FROM ? `${id}-count` : undefined}
              aria-controls={matches.length ? `${id}-skills` : undefined}
              aria-activedescendant={highlighted ? `${id}-skill-${highlighted}` : undefined}
              placeholder="Describe a change, or ask a question"
              className="max-h-[40vh] min-h-[84px] resize-none overflow-y-auto rounded-none border-0 bg-transparent px-2 py-1.5 text-[17px] shadow-none focus-visible:ring-0 md:text-[17px] dark:bg-transparent"
              onChange={(event) => {
                draft.keep({ text: event.target.value });
                setActive(0);
                setMenuClosed(false);
              }}
              onKeyDown={(event) => {
                if (event.nativeEvent.isComposing || event.keyCode === 229) return;
                if (highlighted) {
                  const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
                  if (step) setActive((matches.indexOf(highlighted) + step + matches.length) % matches.length);
                  else if (event.key === "Enter" || event.key === "Tab") pick(highlighted);
                  else if (event.key === "Escape") setMenuClosed(true);
                  else return;
                  event.preventDefault();
                  return;
                }
                if ((event.metaKey || event.ctrlKey) && entersSubmit(event)) submit(event);
              }}
              onPaste={(event) => {
                if (!event.clipboardData.files.length || event.clipboardData.getData("text/plain")) return;
                event.preventDefault();
                addPictures(event.clipboardData.files);
              }}
            />
            {highlighted && (
              <ul id={`${id}-skills`} role="listbox" aria-label="Modes" className="flex flex-col gap-0.5">
                {matches.map((name) => (
                  <li
                    key={name}
                    id={`${id}-skill-${name}`}
                    role="option"
                    aria-selected={name === highlighted}
                    className="flex cursor-pointer items-baseline gap-3 rounded-xl px-3 py-2 text-sm aria-selected:bg-accent"
                    // The textarea keeps focus, so typing carries on after a click.
                    onMouseDown={(event) => event.preventDefault()}
                    onMouseEnter={() => setActive(matches.indexOf(name))}
                    onClick={() => pick(name)}
                  >
                    <span className="font-medium">{SKILLS[name]}</span>
                    <span className="truncate text-muted-foreground">{SKILL_HINTS[name]}</span>
                  </li>
                ))}
              </ul>
            )}
            {pictures.length > 0 && (
              <ul aria-label="Attached pictures" className="flex flex-wrap gap-2 px-2">
                {pictures.map(({ key, file }) => (
                  <li key={key} className="relative">
                    <PicturePreview file={file} />
                    <button
                      type="button"
                      aria-label={`Remove ${file.name}`}
                      disabled={ask.isPending}
                      className="absolute -top-1.5 -right-1.5 rounded-full border bg-background p-0.5"
                      onClick={() => { setPictures((current) => current.filter((picture) => picture.key !== key)); setLeftOut(null); }}
                    >
                      <X size={12} aria-hidden />
                    </button>
                  </li>
                ))}
              </ul>
            )}
            {leftOut && <p role="alert" className="px-2 text-sm [overflow-wrap:anywhere] text-destructive">{leftOut}</p>}
            {text.length >= COUNT_FROM && (
              <p id={`${id}-count`} className={tooLong ? "px-2 text-xs text-destructive" : "px-2 text-xs text-muted-foreground"}>
                {number(text.length)} / {number(MAX_CHARS)} characters
              </p>
            )}
            <div className="flex flex-wrap items-center gap-2">
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button ref={folderButton} type="button" variant="outline" className="h-9 min-w-0 shrink rounded-full px-3 text-sm" disabled={ask.isPending || !list} title={where} aria-label={project ? `Folder: ${project.name}${where ? `, ${where}` : ""}` : list ? "Choose a folder" : "Folder: loading"}>
                    <FolderClosed aria-hidden />
                    <span className="truncate">{project?.name ?? (list && "Choose a folder")}</span>
                    <ChevronDown aria-hidden />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="flex w-72 max-w-(--radix-dropdown-menu-content-available-width) flex-col overflow-hidden">
                  <DropdownMenuItem onSelect={() => setOpening(true)}>
                    <FolderOpen aria-hidden />
                    Open folder…
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <div className="min-h-0 overflow-y-auto">
                    <DropdownMenuRadioGroup value={project?.id} onValueChange={setChosen}>
                      {list?.map((candidate) => (
                        <DropdownMenuRadioItem key={candidate.id} value={candidate.id}>
                          <span className="min-w-0 [overflow-wrap:anywhere]">
                            {candidate.name}
                            <span className="block text-xs text-muted-foreground empty:hidden">{folderHint(candidate, list)}</span>
                          </span>
                        </DropdownMenuRadioItem>
                      ))}
                    </DropdownMenuRadioGroup>
                  </div>
                </DropdownMenuContent>
              </DropdownMenu>
              <input ref={fileInput} type="file" multiple hidden accept={PICTURE_ACCEPT}
                onChange={(event) => {
                  addPictures(event.target.files ?? []);
                  event.target.value = "";
                }} />
              <Button type="button" variant="outline" size="icon-lg" className="rounded-full" aria-label="Attach pictures"
                onClick={() => fileInput.current?.click()} disabled={ask.isPending || pictures.length >= MAX_ATTACHMENTS}>
                <Paperclip aria-hidden />
              </Button>
              {skill && (
                <span className="inline-flex h-9 items-center gap-1 rounded-full border pr-1.5 pl-3 text-sm">
                  {SKILLS[skill]}
                  <button type="button" aria-label={`Remove mode ${SKILLS[skill]}`} disabled={ask.isPending}
                    className="rounded-full p-1 text-muted-foreground hover:text-foreground" onClick={() => draft.keep({ mode: "" })}>
                    <X size={14} aria-hidden />
                  </button>
                </span>
              )}
              <span className="flex-1" />
              <Button type="submit" size="icon-lg" className="rounded-full" aria-label={ask.isPending ? "Sending" : "Send"} disabled={disabled}>
                <ArrowUp aria-hidden />
              </Button>
            </div>
            {failure && <p role="alert" className="px-2 text-sm [overflow-wrap:anywhere] text-destructive">{failure}</p>}
          </form>
          </>
        )}
        {hydrated && !projects.data && inlineError(projects.error) && (
          <p role="alert" className="text-center text-sm text-destructive">
            Couldn’t load folders.{" "}
            <Button type="button" variant="outline" onClick={() => projects.refetch()}>Retry</Button>
          </p>
        )}
        {list && list.length > 0 && <p className="text-center text-sm text-muted-foreground">Ask for a change or ask a question. Lattice works out which, or type / to pick a mode.</p>}
      </div>
    </>
  );
}
