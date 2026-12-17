"use client";

import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { inlineError, usePublish } from "@/lib/api";
import type { PublishRepo } from "@/lib/api-types";
import { useSingleFlight } from "@/lib/use-single-flight";

/** Each state in the owner's words. A state is a word, never a colour alone. */
const STATE: Record<PublishRepo["state"], string> = {
  unpublished: "Not published",
  waiting: "Waiting for the one before it",
  checks: "Waiting for checks",
  fixing: "Being fixed",
  publishing: "Publishing",
  published: "Published",
  stopped: "Stopped",
  kept: "Kept on its branch",
};
const RUNNING = new Set<PublishRepo["state"]>(["waiting", "checks", "fixing", "publishing"]);
/** The only address a link may have: a pull request on GitHub. */
const PULL = /^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/\d+$/;

const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;

/** What the card is about, in one word, from where its repos stand. */
function heading(repos: PublishRepo[]): string {
  if (repos.some(({ state }) => state === "stopped")) return "Publishing stopped";
  if (repos.some(({ state }) => RUNNING.has(state))) return "Publishing";
  if (repos.every(({ state }) => state === "published" || state === "kept")) return repos.some(({ state }) => state === "published") ? "Published" : "Kept on its branch";
  return "Not published yet";
}

/** A repo's lines beneath its name: what is not published and why, or what stopped it, or the pull request. */
function Detail({ repo }: { repo: PublishRepo }) {
  const link = repo.pr && PULL.test(repo.pr.url) ? repo.pr : null;
  const unpushed = repo.commits.length + repo.moreCommits;
  return <>
    {repo.state === "kept" && <p className="text-sm text-muted-foreground">This folder has no GitHub remote. Add one to publish.</p>}
    {link && <a href={link.url} target="_blank" rel="noreferrer noopener" className="w-fit text-sm underline underline-offset-4">Pull request {link.number}</a>}
    {repo.state === "stopped" && repo.reason && !repo.gateFiles && <p className="text-sm [overflow-wrap:anywhere]">{repo.reason}</p>}
    {repo.state === "stopped" && repo.gateFiles && <p className="text-sm [overflow-wrap:anywhere]">
      Lattice’s fix changed {repo.gateFiles.join(", ")}{repo.gateMore > 0 && ` and ${repo.gateMore} more`}, which decide whether the checks pass.
      Pressing Publish again approves {repo.gateFiles.length + repo.gateMore === 1 ? "that change" : "those changes"}.
    </p>}
    {repo.mainChecks.length > 0 && <p className="text-sm [overflow-wrap:anywhere]">
      After the merge, {repo.mainChecks.length === 1 ? "a check" : "checks"} on the main branch failed: {repo.mainChecks.join(", ")}.
    </p>}
    {repo.commits.length > 0 && <div className="text-sm text-muted-foreground">
      <p>Also sends {plural(unpushed, "commit")} of yours that {unpushed === 1 ? "was" : "were"} not pushed yet:</p>
      <ul className="mt-0.5 list-disc pl-5">{repo.commits.map((commit, index) => <li key={index} className="[overflow-wrap:anywhere]">{commit}</li>)}</ul>
      {repo.moreCommits > 0 && <p className="mt-0.5">and {repo.moreCommits} more</p>}
    </div>}
  </>;
}

function Repo({ repo }: { repo: PublishRepo }): ReactNode {
  return <li className="flex min-w-0 flex-col gap-1">
    <p className="[overflow-wrap:anywhere]"><span className="font-medium">{repo.name}</span> · {STATE[repo.state]}</p>
    {repo.branch && <p className="font-mono text-[13px] text-muted-foreground [overflow-wrap:anywhere]">{repo.branch}</p>}
    <Detail repo={repo} />
  </li>;
}

/** Where a finished ask's change stands: on its branch in each folder, and not on GitHub until the owner presses Publish. The state follows each repo to merged, or to the reason it stopped. */
export function Publish({ issueRef, repos, owner }: { issueRef: string; repos: PublishRepo[]; owner: boolean }) {
  const publish = usePublish();
  const once = useSingleFlight();
  const failure = inlineError(publish.error);
  const stopped = repos.some(({ state }) => state === "stopped");
  const unsent = repos.some(({ state }) => state === "unpublished");
  const open = stopped || (!repos.some(({ state }) => RUNNING.has(state)) && (unsent || repos.some(({ state }) => state === "kept")));

  return <section aria-label="Publishing" className="flex flex-col gap-4 rounded-[20px] bg-muted/40 px-5 py-4">
    <h2 className="text-[15px] font-medium">{heading(repos)}</h2>
    {open && !stopped && unsent && <p className="text-sm text-muted-foreground">
      The change is on its branch in your folder, and not on GitHub. Publish sends each branch there, opens a pull request, waits for its checks, fixes what it can, and merges it.
    </p>}
    <ul aria-live="polite" className="flex flex-col gap-4">{repos.map((repo, index) => <Repo key={index} repo={repo} />)}</ul>
    {owner && open && <div className="flex flex-col items-start gap-2">
      <Button size="lg" className="px-4" disabled={publish.isPending} onClick={() => once((done) => publish.mutate(issueRef, { onSettled: done }))}>{stopped ? "Publish again" : "Publish"}</Button>
      {failure && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{failure}</p>}
    </div>}
  </section>;
}
