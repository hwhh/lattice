import type { RepoProject } from "@/lib/api";

/** What tells a project from another of the same name: the folder it is in, its whole path once it was renamed, or its file's name when the reader is
 * told no path. Nothing for a name only one project has. */
export function folderHint({ name, folder, repo }: RepoProject, projects: RepoProject[]): string | undefined {
  if (projects.filter((project) => project.name === name).length < 2) return undefined;
  if (folder === undefined) return repo;
  return folder.endsWith(`/${name}`) ? folder.slice(0, -name.length - 1) || "/" : folder;
}
