"use client";

import { useRef, type ReactNode } from "react";
import { Markdown } from "@/components/ai-elements/markdown";
import { Button } from "@/components/ui/button";
import { inlineError, usePublish, useUpdateIssue } from "@/lib/api";
import type { PublishCard, PublishRepo } from "@/lib/api-types";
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
    {repo.halted && <p className="text-sm text-muted-foreground">
      Publishing was stopped. Anything Lattice had already pushed or opened on GitHub is still there, and a merge that was under way may still have gone through.
    </p>}
    {repo.state === "kept" && <p className="text-sm text-muted-foreground">This folder has no GitHub remote. Add one to publish.</p>}
    {link && <a href={link.url} target="_blank" rel="noreferrer noopener" className="w-fit text-sm underline underline-offset-4">Pull request {link.number}</a>}
    {repo.state === "checks" && repo.reason && <Markdown className="text-sm [overflow-wrap:anywhere]">{repo.reason}</Markdown>}
    {repo.state === "stopped" && repo.reason && !repo.gateFiles && <p className="text-sm [overflow-wrap:anywhere]">{repo.reason}</p>}
    {repo.state === "stopped" && repo.gateFiles && <p className="text-sm [overflow-wrap:anywhere]">
      Lattice’s fix changed {repo.gateFiles.join(", ")}{repo.gateMore > 0 && ` and ${repo.gateMore} more`}, which decide whether the checks pass.
      Pressing Publish again approves {repo.gateFiles.length + repo.gateMore === 1 ? "that change" : "those changes"}.
    </p>}
    {repo.mainChecks.length > 0 && <p className="text-sm [overflow-wrap:anywhere]">
      After the merge, {repo.mainChecks.length === 1 ? "a check" : "checks"} on the main branch failed: {repo.mainChecks.join(", ")}.
    </p>}
    {repo.commitsUnknown && <p className="text-sm text-muted-foreground">
      GitHub could not be checked when this started, so this may also send commits of yours that are not there yet.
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
    {repo.branch && <p className="font-mono text-[13px] text-muted-foreground [overflow-wrap:anywhere]">{repo.branch}{repo.gateFiles && ` · ${repo.head}`}</p>}
    <Detail repo={repo} />
  </li>;
}

/** Where a finished ask's change stands: on its branch in each folder, and not on GitHub until the owner presses Publish. The state follows each repo to merged, or to the reason it stopped. After a press or a stop the button is gone, so focus goes to the heading, which a screen reader hears change. */
export function Publish({ issueRef, card: { repos, stop }, owner }: { issueRef: string; card: PublishCard; owner: boolean }) {
  const publish = usePublish();
  const halt = useUpdateIssue({ inlineErrors: true });
  const once = useSingleFlight();
  const title = useRef<HTMLHeadingElement>(null);
  const failure = inlineError(publish.error) ?? inlineError(halt.error);
  const stopped = repos.find(({ state }) => state === "stopped");
  const unsent = repos.some(({ state }) => state === "unpublished");
  const running = repos.some(({ state }) => RUNNING.has(state));
  const open = stopped || (!running && (unsent || repos.some(({ state }) => state === "kept")));
  const sent = (done: () => void) => ({ onSuccess: () => title.current?.focus(), onSettled: done });

  return <section aria-label="Publishing" className="flex flex-col gap-4 rounded-[20px] bg-muted/40 px-5 py-4">
    <div aria-live="polite"><h2 ref={title} tabIndex={-1} className="text-[15px] font-medium outline-none">{heading(repos)}</h2></div>
    {open && !stopped && unsent && <p className="text-sm text-muted-foreground">
      The change is on its branch in your folder, and not on GitHub. Publish sends each branch there, opens a pull request, waits for its checks, fixes what it can, and merges it.
    </p>}
    <ul aria-live="polite" className="flex flex-col gap-4">{repos.map((repo, index) => <Repo key={index} repo={repo} />)}</ul>
    {owner && (open || (running && stop)) && <div className="flex flex-col items-start gap-2">
      {open && <Button size="lg" className="px-4" disabled={publish.isPending} onClick={() => once((done) => publish.mutate({ ref: issueRef, parkClaimId: stopped?.parkClaimId }, sent(done)))}>{stopped ? "Publish again" : "Publish"}</Button>}
      {!open && stop && <Button variant="ghost" size="sm" className="-ml-2.5 text-muted-foreground" disabled={halt.isPending}
        onClick={() => once((done) => halt.mutate({ ref: stop, status: "canceled" }, sent(done)))}>Stop publishing</Button>}
      {failure && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{failure}</p>}
    </div>}
  </section>;
}
