"use client";

import { Plus } from "lucide-react";
import { useState, type FormEvent } from "react";
import { NewProjectDialog } from "@/components/layout/new-project-dialog";
import { Fault, Section } from "@/components/settings/section";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { inlineError, useDeleteProject, useProjects, useUpdateProject, type RepoProject } from "@/lib/api";

export function ProjectsSection() {
  const projects = useProjects();
  return (
    <Section
      title="Projects"
      action={<NewProjectDialog><Button className="h-10 px-4"><Plus aria-hidden /> New project</Button></NewProjectDialog>}
    >
      {projects.isError && !projects.data ? (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn’t load projects. <Button variant="outline" size="sm" onClick={() => projects.refetch()}>Retry</Button>
        </p>
      ) : !projects.data ? <p role="status" className="text-sm text-muted-foreground">Loading projects…</p> : (
        <ul className="flex flex-col">
          {projects.data.map((project) => (
            <li key={project.id} className="flex items-center gap-3.5 border-b py-3.5">
              <span aria-hidden className="size-3 shrink-0 rounded-full" style={{ background: project.color }} />
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="truncate text-sm">{project.name}</span>
                <span className="truncate text-[13px] text-muted-foreground">{project.repo}</span>
              </div>
              <span className="rounded-md bg-muted px-1.5 py-0.5 font-mono text-xs text-muted-foreground">{project.key}</span>
              <EditProject project={project} />
            </li>
          ))}
        </ul>
      )}
      <p className="text-[13px] text-muted-foreground">Edit changes a project’s name, colour or description, or deletes it. Its key never changes.</p>
    </Section>
  );
}

/** Edit form and delete, each refused write shown inline. Its fields start from the project every time it opens. */
function EditProject({ project }: { project: RepoProject }) {
  const update = useUpdateProject();
  const remove = useDeleteProject();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(project.name);
  const [description, setDescription] = useState(project.description);
  const [color, setColor] = useState(project.color);
  const [maxBlocks, setMaxBlocks] = useState<string>(String(project.executionSettings?.maxBlocks ?? 7));
  const [maxDepth, setMaxDepth] = useState<string>(String(project.executionSettings?.maxDepth ?? 3));
  const [missing, setMissing] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const reset = (next: boolean) => {
    setOpen(next);
    setName(project.name);
    setDescription(project.description);
    setColor(project.color);
    setMaxBlocks(String(project.executionSettings?.maxBlocks ?? 7));
    setMaxDepth(String(project.executionSettings?.maxDepth ?? 3));
    setMissing(false);
    setConfirming(false);
    update.reset();
    remove.reset();
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!name.trim()) return setMissing(true);
    setMissing(false);
    const mb = Number(maxBlocks) || 7;
    const md = Number(maxDepth) || 3;
    update.mutate(
      { key: project.key, name, description, color, executionSettings: { scopeMode: "auto", maxBlocks: mb, maxDepth: md } },
      { onSuccess: () => setOpen(false) },
    );
  };

  return (
    <Dialog open={open} onOpenChange={reset}>
      <DialogTrigger asChild>
        <Button variant="ghost" className="h-10 px-3" aria-label={`Edit ${project.name}`}>Edit</Button>
      </DialogTrigger>
      <DialogContent>
        <form onSubmit={submit} noValidate className="grid gap-4">
          <DialogHeader>
            <DialogTitle>Edit {project.name}</DialogTitle>
            <DialogDescription className="sr-only">Change the name, colour or description, or delete the project.</DialogDescription>
          </DialogHeader>
          <div className="grid grid-cols-[1fr_6rem] gap-3">
            <div className="grid gap-1.5">
              <Label htmlFor="edit-project-name">Name</Label>
              <Input id="edit-project-name" className="h-10" value={name} onChange={(e) => setName(e.target.value)} aria-invalid={missing} />
            </div>
            <div className="grid gap-1.5">
              <Label htmlFor="edit-project-key">Key</Label>
              <Input id="edit-project-key" className="h-10 font-mono" value={project.key} readOnly />
            </div>
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="edit-project-description">Description</Label>
            <Textarea id="edit-project-description" value={description} onChange={(e) => setDescription(e.target.value)} rows={3} />
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="edit-project-color">Colour</Label>
            <div className="flex items-center gap-3">
              <span aria-hidden className="size-3 shrink-0 rounded-full" style={{ background: color }} />
              <Input id="edit-project-color" className="h-10 font-mono" value={color} onChange={(e) => setColor(e.target.value)} />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="grid gap-1.5">
              <Label htmlFor="edit-project-blocks">Max PRs per plan (Auto up to)</Label>
              <select
                id="edit-project-blocks"
                className="h-10 w-full rounded-xl border bg-background px-3 text-sm"
                value={maxBlocks}
                onChange={(e) => setMaxBlocks(e.target.value)}
              >
                {[1, 3, 5, 7].map((n) => <option key={n} value={n}>{n} PR{n === 1 ? "" : "s"}</option>)}
              </select>
            </div>
            <div className="grid gap-1.5">
              <Label htmlFor="edit-project-depth">Planning depth</Label>
              <select
                id="edit-project-depth"
                className="h-10 w-full rounded-xl border bg-background px-3 text-sm"
                value={maxDepth}
                onChange={(e) => setMaxDepth(e.target.value)}
              >
                {[1, 2, 3, 4, 5].map((n) => <option key={n} value={n}>{n === 1 ? "1 level (Flat PRs)" : `${n} levels`}</option>)}
              </select>
            </div>
          </div>
          {missing && <p role="alert" className="text-sm text-destructive">Give the project a name.</p>}
          <Fault message={inlineError(update.error)} />
          <Fault message={inlineError(remove.error)} />
          {confirming ? (
            <div className="grid gap-3 rounded-xl bg-destructive/10 p-3">
              <p className="text-sm">Delete {project.name}? Its asks go with it, and this can’t be undone.</p>
              <div className="flex gap-2">
                <Button type="button" variant="outline" className="h-10 px-4" onClick={() => setConfirming(false)}>Keep it</Button>
                <Button type="button" variant="destructive" className="h-10 px-4" disabled={remove.isPending} onClick={() => remove.mutate(project.key, { onSuccess: () => setOpen(false) })}>
                  Delete {project.name}
                </Button>
              </div>
            </div>
          ) : (
            <DialogFooter className="sm:justify-between">
              <Button type="button" variant="ghost" className="h-10 px-4 text-destructive" onClick={() => setConfirming(true)}>Delete project</Button>
              <Button type="submit" className="h-10 px-4" disabled={update.isPending}>Save</Button>
            </DialogFooter>
          )}
        </form>
      </DialogContent>
    </Dialog>
  );
}
