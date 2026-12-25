"use client";

import { useInfiniteQuery, useIsMutating, useMutation, useQueries, useQuery, useQueryClient, type InvalidateQueryFilters, type MutationKey } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import { toast } from "sonner";
import type { Attachment, AttachmentCreate } from "@/contract/attachments";
import type { RunHistoryEntry, Stage, StageStatus } from "@/contract/dispatch";
import type {
  Board,
  Difficulty,
  ExecutionSettings,
  ExecutorConfig,
  ExecutorPatchInput,
  ExecutorProvider,
  Executors,
  IssueComment,
  IssueDetail,
  ModelTier,
  ModelTierInput,
  Models,
  Retried,
  RetryRequest,
  StagePauseInput,
  Trace,
  Transcript,
  UpdateIssueInput,
  Work,
} from "@/lib/api-types";
import type { Project, SkillName } from "@/lib/domain/model";
import { titlesOf, type Titles } from "@/lib/domain/words";
import { askTitle } from "@/lib/domain/work-view";
import { pictureUpload } from "@/lib/picture";

export type { Difficulty, ExecutionSettings, ExecutorConfig, ExecutorProvider, IssueComment, ModelTier, Trace, Work };
/** A project as `GET /api/projects` lists it, labelled with the repo it is mapped to, and for the owner with the folder it is of, when it has one on that machine. */
export type RepoProject = Project & { repo: string; folder?: string; executionSettings?: ExecutionSettings };

/** Agents change state through the API, so views poll to stay current. */
const LIVE_INTERVAL_MS = 4000;
/** A read whose view says when its data is stale. The next poll is its retry: with no automatic retry a failed read stays an error until one succeeds, so the notice cannot clear while Retry is still pending. */
const POLLED = { refetchInterval: LIVE_INTERVAL_MS, retry: false } as const;

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    /** The asks that keep a delete from going ahead (`has_dependents`), by identifier. */
    readonly dependents: string[] = [],
  ) {
    super(message);
  }
}

/** The refusals whose own message names an ask or a folder by its identifier, in words that do not. */
const REFUSED: Record<string, string> = {
  not_found: "This is no longer here. It may have been deleted.",
  dependent_not_replannable: "Another ask depends on this one and can’t be planned again without it, so this can’t be canceled.",
  not_replyable: "This can’t be sent back by editing its words.",
  too_many_attachments: "This ask already has as many pictures as it can hold.",
  publishing: "Publishing is already under way. It stops here if it needs you.",
  not_finished: "Only a finished ask can be published.",
  nothing_to_publish: "This ask left no change on a branch to publish.",
};

/** A refused write's message for inline display. */
export const inlineError = (error: Error | null) => error?.message ?? null;

/** Set once the user signs out. The page then shows its signed-out state, so a request still in flight must not bounce them back to sign-in. */
let signedOut = false;
const signedOutListeners = new Set<() => void>();

function markSignedOut() {
  signedOut = true;
  signedOutListeners.forEach((listener) => listener());
}

export function useSignedOut(): boolean {
  return useSyncExternalStore(
    (listener) => {
      signedOutListeners.add(listener);
      return () => void signedOutListeners.delete(listener);
    },
    () => signedOut,
    () => false,
  );
}

export async function request<T>(path: string, init?: { method?: string; body?: unknown }): Promise<T> {
  const method = init?.method ?? "GET";
  const headers: HeadersInit = init?.body === undefined ? {} : { "content-type": "application/json" };
  const response = await fetch(`/api${path}`, {
    method,
    headers,
    body: init?.body === undefined ? undefined : JSON.stringify(init.body),
  });
  // /auth/login is the API's route, not a page in the export, so the router cannot reach it.
  // eslint-disable-next-line @next/next/no-location-assign-relative-destination
  if (response.status === 401 && !signedOut) window.location.assign("/auth/login");
  if (response.status === 204) return undefined as T;
  const json = await response.json();
  if (!response.ok) throw new ApiError(response.status, json.error?.code ?? "error", REFUSED[json.error?.code] ?? json.error?.message ?? response.statusText, json.error?.dependents);
  return json as T;
}

function projectsQuery(kind: "projects" | "layout-projects", enabled: boolean) {
  return { queryKey: [kind], queryFn: () => request<{ projects: RepoProject[] }>("/projects").then((r) => r.projects), enabled };
}

export function useProjects({ enabled = true } = {}) {
  return useQuery(projectsQuery("projects", enabled));
}

/** The sidebar's projects, under their own key for the same reason as `useLayoutWork`. Polled, so a project made outside this tab gets its group. */
export function useLayoutProjects() {
  return useQuery({ ...projectsQuery("layout-projects", useHydrated()), ...POLLED });
}

const noSubscription = () => () => {};

/** False on the server and while hydrating, then true: what a layout shows only after hydration waits on this, so server and client markup agree. */
export function useHydrated(): boolean {
  return useSyncExternalStore(noSubscription, () => true, () => false);
}

/** The work view of every repo, polled. */
function workQuery(enabled: boolean) {
  return { queryKey: ["layout-work"], queryFn: () => request<Work>("/work"), enabled, ...POLLED };
}

/** An empty key waits, so a view can call it before it knows the project. */
export function useBoard(projectKey: string) {
  return useQuery({
    enabled: projectKey !== "",
    queryKey: ["board", projectKey],
    queryFn: () => request<Board>(`/projects/${projectKey}/board`),
    ...POLLED,
  });
}

/** The rail polls independently of pages so a streamed page never hydrates from the layout’s cache. */
export function useLayoutWork() {
  return useQuery(workQuery(useHydrated()));
}

const issueQuery = (ref: string | null) => ({ queryKey: ["issue", ref], queryFn: () => request<IssueDetail>(`/issues/${ref}`) });

export function useIssue(ref: string | null) {
  return useQuery({ ...issueQuery(ref), enabled: !!ref, refetchInterval: LIVE_INTERVAL_MS });
}

/** The titles the words about `trace` need: its own parts', and those of the work outside it that it waits on. The work view has most of the latter; the rest (a part that was split up, say) are read one by one. */
export function useTitles(trace: Pick<Trace, "leaf" | "children" | "leaves">): Titles {
  const work = useLayoutWork();
  const known = titlesOf(work.data, [...trace.children, ...trace.leaves]);
  const unknown = work.isPending ? [] : [...new Set([trace.leaf, ...trace.children].flatMap((part) => part.blockedBy))].filter((id) => !known.has(id));
  const read = useQueries({ queries: unknown.map(issueQuery) }).flatMap(({ data }) => (data ? [data.issue] : []));
  return new Map([...known, ...read.map(({ identifier, title }) => [identifier, title] as const)]);
}

/** An issue's whole life. The issue page reads only this key, so it never shares `["issue", ref]` data. A 404 is not retried (see src/components/providers.tsx). */
export function useTrace(ref: string | null) {
  return useQuery({
    queryKey: ["trace", ref],
    queryFn: () => request<Trace>(`/issues/${ref}/trace`),
    enabled: !!ref,
    // A missing issue stays missing; polling it only repeats the 404.
    refetchInterval: (query) => (query.state.error instanceof ApiError && query.state.error.status === 404 ? false : LIVE_INTERVAL_MS),
  });
}

/** One run's transcript, owner only; a null claim (no run yet) waits. It is polled while the last answer says the run is live; a finished run's never changes, and an error is not polled or retried: Retry is the user's. `running` polls on through an error, for a line that has no Retry and is there only while the run is. */
export function useTranscript(ref: string, claim: string | null, running = false) {
  return useQuery({
    queryKey: ["transcript", ref, claim],
    queryFn: () => request<Transcript>(`/issues/${encodeURIComponent(ref)}/runs/${encodeURIComponent(claim!)}/transcript`),
    enabled: !!claim,
    retry: false,
    refetchInterval: (query) => (running || (query.state.data?.live && !query.state.error) ? LIVE_INTERVAL_MS : false),
  });
}

export function useRuns(ref: string | null) {
  return useQuery({
    queryKey: ["runs", ref],
    queryFn: () => request<{ runs: RunHistoryEntry[] }>(`/issues/${ref}/runs`).then((r) => r.runs),
    enabled: !!ref,
    refetchInterval: LIVE_INTERVAL_MS,
  });
}

/**
 * Every write can change readiness anywhere in the graph, so successful mutations refresh all cached views, as does a 409.
 * `invalidate` narrows that for a write whose own subject is gone, so its still-mounted queries are not refetched into a 404.
 */
export function useApiMutation<TInput, TResult>(
  mutationFn: (input: TInput) => Promise<TResult>,
  successMessage?: string,
  inlineErrors = false,
  invalidate?: (input: TInput) => InvalidateQueryFilters,
  mutationKey?: MutationKey,
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey,
    mutationFn,
    onSuccess: (_result, input) => {
      if (successMessage) toast.success(successMessage);
      return queryClient.invalidateQueries(invalidate?.(input));
    },
    onError: (error, input) => {
      // A 409 means the view the write was made from is stale, so it is refreshed; the write itself is never retried.
      if (error instanceof ApiError && error.status === 409) void queryClient.invalidateQueries(invalidate?.(input));
      if (!inlineErrors) toast.error(error.message);
    },
  });
}

/** Opens a local folder as a project, or finds the one that has it; the server writes its profile file, which the worker picks up between runs. The project joins the cached
 * lists before they are refetched, so a failed refetch leaves a list that holds it. */
export const useOpenFolder = () => {
  const queryClient = useQueryClient();
  const add = (project: RepoProject) => {
    for (const kind of ["projects", "layout-projects"]) {
      queryClient.setQueryData<RepoProject[]>([kind], (list) => (list?.some((p) => p.key === project.key) ? list : list && [...list, project]));
    }
  };
  return useApiMutation(
    (path: string) =>
      request<{ project: RepoProject }>("/projects/folders", { method: "POST", body: { path } }).then((r) => {
        add(r.project);
        return r.project;
      }),
    undefined,
    true,
  );
};

/** One level of a folder, as `POST /api/folders` lists it: its real path, some sub-folders' names, and the name to continue after (null at the end). */
export type FolderListing = { path: string; folders: string[]; after: string | null };

/** The folder at `path` (null is home), a page at a time. Each folder is its own query, so a slow reply for one never shows in another. */
export const useFolderListing = (path: string | null, enabled: boolean) =>
  useInfiniteQuery({
    queryKey: ["folders", path],
    queryFn: ({ pageParam }) => request<FolderListing>("/folders", { method: "POST", body: { path, after: pageParam } }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.after,
    enabled,
    retry: false,
    gcTime: 0, // a folder is listed afresh each time it is entered
  });

/** The project's fields the owner may change; its key never does. */
type ProjectEdit = { key: string; name: string; description: string; color: string; executionSettings?: ExecutionSettings | null };

export const useUpdateProject = () =>
  useApiMutation(
    ({ key, ...fields }: ProjectEdit) =>
      request<{ project: Project }>(`/projects/${encodeURIComponent(key)}`, { method: "PATCH", body: fields }).then((r) => r.project),
    undefined,
    true,
  );

/** Deletes what is at `path`. Refused while other open asks wait for work there: the refusal names them by title. */
async function remove(path: string): Promise<void> {
  try {
    await request<void>(path, { method: "DELETE" });
  } catch (error) {
    if (!(error instanceof ApiError) || error.code !== "has_dependents") throw error;
    const waiting = await Promise.all(error.dependents.map((ref) => issueQuery(ref).queryFn()));
    throw new ApiError(error.status, error.code, `This can’t be deleted while other asks wait for work in it: ${waiting.map(({ issue }) => issue.title).join(", ")}. Let the work finish, or cancel those asks first.`);
  }
}

/** Deletes a project. Its board is left alone, so a page still showing it is not refetched into a 404. */
export const useDeleteProject = () =>
  useApiMutation(
    (key: string) => remove(`/projects/${encodeURIComponent(key)}`),
    undefined,
    true,
    (key) => ({ predicate: (query) => !(query.queryKey[0] === "board" && query.queryKey[1] === key) }),
  );

/** Deletes an ask and its parts. Refused (409) while other unresolved asks depend on it. Its own queries are left alone, so a page still showing it is not refetched into a 404. */
export const useDeleteIssue = () =>
  useApiMutation(
    (ref: string) => remove(`/issues/${encodeURIComponent(ref)}`),
    undefined,
    true,
    (ref) => ({ predicate: (query) => String(query.queryKey[1]).toLowerCase() !== ref.toLowerCase() }),
  );

/** The sign-in routes are the API's own, outside the /api prefix. Their errors are `{detail}`. */
async function authRequest<T>(path: string, init?: { method?: string }): Promise<T> {
  const response = await fetch(path, { method: init?.method ?? "GET" });
  // eslint-disable-next-line @next/next/no-location-assign-relative-destination
  if (response.status === 401 && !signedOut) window.location.assign("/auth/login");
  if (response.status === 204) return undefined as T;
  const json = await response.json();
  if (!response.ok) throw new ApiError(response.status, "error", json.detail ?? response.statusText);
  return json as T;
}

export type Session = { id: string; role: "owner" | "member" };
export type Member = { id: string; github_id: string; enabled: boolean };
/** A GitHub account as `api.github.com` returns it. */
export type GithubUser = { id: number; login: string; avatar_url: string };

/** Who is signed in: Settings, and a park card offering the owner its action. `enabled` keeps a layout from fetching what a page may also read. */
export function useSession(enabled: boolean) {
  return useQuery({ queryKey: ["session"], queryFn: () => authRequest<Session>("/auth/session"), enabled });
}

export function useLogout() {
  return useMutation({
    mutationFn: () => authRequest<void>("/auth/logout", { method: "POST" }),
    // /auth/login would send a user still signed in to GitHub straight back in, so the page says it is signed out instead.
    onSuccess: markSignedOut,
  });
}

/** The people who may sign in. Only the owner may read it, so a member's 403 is an error the caller may ignore. */
export function useMembers(enabled: boolean) {
  return useQuery({ queryKey: ["members"], queryFn: () => authRequest<Member[]>("/auth/members"), enabled, retry: false });
}

export type ConnectionWindow = { window: "five_hour" | "weekly"; usedPercent: number; resetsAt: string | null };
/** A provider login as `GET /api/connections` reads it. */
export type Connection = {
  provider: "claude" | "codex" | "antigravity" | "ollama";
  state: "connected" | "limit_reached" | "signed_out" | "not_set_up" | "error";
  plan: string | null;
  detail: strOrNull;
  windows: ConnectionWindow[];
  manualResetsAvailable?: number | null;
  wakeAvailable?: boolean;
  checkedAt: string;
};
type strOrNull = string | null;

/** Send a Wake-on-LAN magic packet for the configured Ollama host. Owner-only. */
export function useWakeOllama() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => request<{ ok: boolean }>("/connections/ollama/wake", { method: "POST" }),
    onSuccess: () => {
      window.setTimeout(() => void client.invalidateQueries({ queryKey: ["connections"] }), 5000);
    },
  });
}

/** Each read starts the provider CLIs, so it runs on demand only: no polling, no focus refetch, no retry. Owner-only. */
export function useConnections(enabled: boolean) {
  return useQuery({
    queryKey: ["connections"],
    queryFn: async () => (await request<{ connections: Connection[] }>("/connections")).connections,
    enabled,
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    // Each check starts both provider CLIs, so only opening the section or Check again runs one.
    refetchOnReconnect: false,
  });
}

const MODELS = ["models"];

/** Each tier's model and thinking level. Any signed-in user may read it; only the owner may change it. */
export function useModels(enabled: boolean) {
  return useQuery({ queryKey: MODELS, queryFn: () => request<Models>("/models"), enabled, retry: false });
}

/** Saves in flight on any tier. Settings allows one at a time, so each response (every tier) is the latest and survives a section switch. */
export function useModelsSaving() {
  return useIsMutating({ mutationKey: MODELS }) > 0;
}

/** Sets one tier. The response lists every tier, so it replaces the cached list rather than refetching the whole app. */
export function useSetModelTier() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: MODELS,
    mutationFn: (tier: ModelTierInput) => request<Models>("/models", { method: "PATCH", body: tier }),
    // A refresh still in flight read the tiers before this save, so it is dropped rather than let land over the response.
    onSuccess: async (models) => {
      await queryClient.cancelQueries({ queryKey: MODELS });
      queryClient.setQueryData(MODELS, models);
    },
    // A toast, not the row, reports a refusal: the owner may have left the section before it arrives.
    onError: (error) => toast.error(error.message),
  });
}

const EXECUTORS = ["executors"];

export function useExecutors(enabled: boolean) {
  return useQuery({ queryKey: EXECUTORS, queryFn: () => request<Executors>("/executors"), enabled, retry: false });
}

export function useSetExecutor() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: EXECUTORS,
    mutationFn: (input: ExecutorPatchInput) => request<Executors>("/executors", { method: "PATCH", body: input }),
    onSuccess: async (executors) => {
      await queryClient.cancelQueries({ queryKey: EXECUTORS });
      queryClient.setQueryData(EXECUTORS, executors);
      await queryClient.invalidateQueries({ queryKey: MODELS });
    },
    onError: (error) => toast.error(error.message),
  });
}

async function github<T>(path: string): Promise<T> {
  const response = await fetch(`https://api.github.com${path}`, { headers: { accept: "application/vnd.github+json" } });
  if (response.status === 404) throw new ApiError(404, "not_found", "GitHub user not found");
  if (!response.ok) throw new ApiError(response.status, "error", "Couldn’t reach GitHub. Try again in a moment");
  return (await response.json()) as T;
}

/** A member's login and avatar, which the API does not store. A failed lookup leaves the row to show its id. */
export function useGithubUser(githubId: string) {
  return useQuery({
    queryKey: ["github-user", githubId],
    queryFn: () => github<GithubUser>(`/user/${encodeURIComponent(githubId)}`),
    retry: false,
    staleTime: Infinity,
  });
}

const membersOnly = () => ({ queryKey: ["members"] });

/** Looks the username up on GitHub, then admits its id. */
export const useAddMember = () =>
  useApiMutation(
    async (login: string) => {
      const user = await github<GithubUser>(`/users/${encodeURIComponent(login.trim())}`);
      if (!Number.isInteger(user.id) || user.id <= 0) throw new ApiError(502, "error", "GitHub didn’t return a valid account. Try again in a moment");
      return authRequest<Member>(`/auth/members/${user.id}`, { method: "POST" });
    },
    undefined,
    true,
    membersOnly,
  );

export const useRemoveMember = () =>
  useApiMutation((githubId: string) => authRequest<void>(`/auth/members/${encodeURIComponent(githubId)}`, { method: "DELETE" }), undefined, true, membersOnly);

const STAGE_WRITE = ["stage-write"];

/** Pauses or resumes one stage, or with no `stage` the whole team in one write. */
export const useSetStagePaused = () =>
  useApiMutation(
    ({ stage, paused }: { stage?: Stage; paused: boolean }) =>
      request<{ stages: StageStatus[] }>("/stages", { method: "PATCH", body: { stage, paused } satisfies StagePauseInput }),
    undefined,
    true,
    undefined,
    STAGE_WRITE,
  );

/** True while a pause or resume is in flight, whichever component started it: the write outlives a closed Settings dialog. */
export const useStageWritePending = () => useIsMutating({ mutationKey: STAGE_WRITE }) > 0;

/**
 * Files an ask, with its pictures. With none it is one write, sent straight to its stage. With pictures the ask is
 * first saved in Backlog, where no agent can claim it, then each picture is stored, and only then is it sent: an agent
 * never starts on an ask whose pictures are still uploading. If a picture is refused the saved ask is deleted again,
 * so the composer still holds the only copy and the owner can retry. `onSaved` runs as soon as the ask is sent, before the views refetch.
 */
export const useAsk = () =>
  useApiMutation(
    async ({ projectId, text, files, skill, onSaved }: { projectId: string; text: string; files: File[]; skill: SkillName | null; onSaved?: () => void }) => {
      const sent = (issue: IssueDetail["issue"]) => {
        onSaved?.();
        return issue;
      };
      const create = (status: "todo" | "backlog") =>
        request<{ issue: IssueDetail["issue"] }>("/issues", {
          method: "POST",
          // The API takes a forced skill only with stage plan, where scope reads it.
          body: { projectId, title: askTitle(text), description: text, status, stage: "plan", ...(skill && { executionSettings: { skill } }) },
        }).then((r) => r.issue);
      if (files.length === 0) return create("todo").then(sent);
      // Prepared before anything is saved: a picture the browser cannot read stops the ask here.
      const pictures = await Promise.all(files.map(pictureUpload));
      const issue = await create("backlog");
      try {
        for (const picture of pictures) await request(`/issues/${issue.id}/attachments`, { method: "POST", body: picture });
        return await request<{ issue: IssueDetail["issue"] }>(`/issues/${issue.id}`, { method: "PATCH", body: { status: "todo" } }).then((r) => sent(r.issue));
      } catch (error) {
        await request<void>(`/issues/${issue.id}`, { method: "DELETE" }).catch(() => undefined);
        throw error;
      }
    },
    undefined,
    true,
  );

/** `inlineErrors`: the caller shows a refused write itself, so it is not also toasted. */
export const useUpdateIssue = ({ inlineErrors = false } = {}) =>
  useApiMutation(
    ({ ref, ...input }: UpdateIssueInput & { ref: string }) =>
      request<{ issue: IssueDetail["issue"] }>(`/issues/${ref}`, { method: "PATCH", body: input }).then((r) => r.issue),
    undefined,
    inlineErrors,
  );

/** Sends parked issues back to their queue, only if each is still parked by the claim the owner saw. A refused write is shown inline. */
export const useSendBack = () =>
  useApiMutation(
    (items: { id: string; claimId: string }[]) => request<Retried>("/issues/retry", { method: "POST", body: { items } satisfies RetryRequest }),
    undefined,
    true,
  );

/** Tries a failed or stopped ask again as a new ask, with the owner's words if any: the new ask, or the open one the same retry already filed. A refused write is shown inline. */
export const useTryAgain = () =>
  useApiMutation(
    ({ ref, text, onSaved }: { ref: string; text: string; onSaved: () => void }) =>
      request<{ issue: IssueDetail["issue"] }>(`/issues/${encodeURIComponent(ref)}/retry`, { method: "POST", body: { text } }).then((r) => {
        onSaved();
        return r.issue;
      }),
    undefined,
    true,
  );

/** Publishes a finished ask: each repo it changed, one after another. A refusal is shown inline, and so is a press that never reached the server. */
export const usePublish = () =>
  useApiMutation(
    ({ ref, parkClaimId }: { ref: string; parkClaimId?: string }) =>
      request<{ parts: string[] }>(`/issues/${encodeURIComponent(ref)}/publish`, { method: "POST", body: { parkClaimId } }).catch((error: unknown) => {
        throw error instanceof ApiError ? error : new Error("Couldn’t reach Lattice. Press again to retry.");
      }),
    undefined,
    true,
  );

/** An issue's pictures, without their bytes; `attachmentUrl` serves those. */
export function useAttachments(ref: string | null) {
  return useQuery({
    queryKey: ["attachments", ref],
    queryFn: () => request<{ attachments: Attachment[] }>(`/issues/${ref}/attachments`).then((r) => r.attachments),
    enabled: !!ref,
  });
}

export const attachmentUrl = (id: string) => `/api/attachments/${encodeURIComponent(id)}`;

/** Stores one picture on an issue. A refused upload is shown by the caller. */
export const useAddAttachment = () =>
  useApiMutation(
    ({ ref, picture }: { ref: string; picture: AttachmentCreate }) =>
      request<{ attachment: Attachment }>(`/issues/${ref}/attachments`, { method: "POST", body: picture }).then((r) => r.attachment),
    undefined,
    true,
  );

export const useDeleteAttachment = () => useApiMutation((id: string) => request<void>(`/attachments/${encodeURIComponent(id)}`, { method: "DELETE" }));

/** `onSaved` runs as soon as the message is stored, before the views refetch. */
export const useAddComment = () =>
  useApiMutation(
    ({ ref, body, onSaved }: { ref: string; body: string; onSaved: (comment: IssueComment) => void }) =>
      request<{ comment: IssueComment }>(`/issues/${encodeURIComponent(ref)}/comments`, { method: "POST", body: { body, notifyPm: true } }).then((r) => {
        onSaved(r.comment);
        return r.comment;
      }),
    undefined,
    true,
  );
