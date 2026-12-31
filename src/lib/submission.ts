"use client";

import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { AttachmentCreate } from "@/contract/attachments";
import { ApiError, request, useApiMutation, useHydrated, useSession } from "@/lib/api";
import type { IssueDetail } from "@/lib/api-types";
import type { SkillName } from "@/lib/domain/model";
import { askTitle } from "@/lib/domain/work-view";
import { pictureUpload } from "@/lib/picture";

type Draft = { projectId: string; text: string; skill: SkillName | null; files: File[]; sent: () => void; failed: () => void };
// List the pending asks without loading their pictures. Only a retry reads the full value.
export type Pending = [owner: string, projectId: string, submissionId: string, title: string];
const STORE = "asks";

async function storage<T>(mode: IDBTransactionMode, run: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open("lattice.submissions", 1);
    open.onupgradeneeded = () => open.result.createObjectStore(STORE);
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
  try {
    return await new Promise<T>((resolve, reject) => {
      const tx = db.transaction(STORE, mode, { durability: "strict" });
      const result = run(tx.objectStore(STORE));
      tx.oncomplete = () => resolve(result.result);
      tx.onabort = () => reject(tx.error);
    });
  } finally {
    db.close();
  }
}

function askBody(projectId: string, description: string, submissionId: string, skill?: SkillName | null, pictures?: AttachmentCreate[]) {
  return {
    projectId, description, submissionId, pictures, title: askTitle(description), status: "todo", stage: "plan",
    ...(skill && { executionSettings: { skill } }),
  };
}

async function postAsk(body: ReturnType<typeof askBody> & { sourceAnswerId?: string }, owner?: string) {
  const headers = owner ? { "X-Lattice-Submission-Owner": owner } : undefined;
  const { issue } = await request<{ issue: IssueDetail["issue"] }>("/issues", { method: "POST", headers, body });
  if (!issue?.id) throw new Error("Couldn’t confirm delivery.");
  return issue;
}

export const useFollowup = () =>
  useApiMutation(
    ({ projectId, text, submissionId, sourceAnswerId }: { projectId: string; text: string; submissionId: string; sourceAnswerId: string }) =>
      postAsk({ ...askBody(projectId, text, submissionId), sourceAnswerId }),
    undefined,
    true,
  );

async function save(owner: string, draft: Draft) {
  const pictures = await Promise.all(draft.files.map(pictureUpload));
  const body = askBody(draft.projectId, draft.text, crypto.randomUUID(), draft.skill, pictures);
  const key: Pending = [owner, body.projectId, body.submissionId, body.title];
  await storage("readwrite", (store) => store.add(body, key)).catch(() => {
    throw new Error("Couldn’t save this ask in your browser. Check site storage and try again.");
  });
  return { body, key };
}

const remove = (key: Pending) => storage("readwrite", (store) => store.delete(key));

async function recover(key: Pending) {
  const body = await storage<ReturnType<typeof askBody> | undefined>("readonly", (store) => store.get(key));
  if (!body) throw new Error("This ask is no longer pending. Check your open asks.");
  return { body, key };
}

export function useNewAsk() {
  const client = useQueryClient();
  const session = useSession(useHydrated());
  const owner = session.data?.role === "owner" ? session.data.ownerId : null;
  const queryKey = ["submissions", owner];
  const sending = useIsMutating({ mutationKey: queryKey }) > 0;
  const pending = useQuery({
    queryKey, enabled: !!owner, retry: false, staleTime: 0,
    queryFn: async () => {
      const range = IDBKeyRange.bound([owner], [owner, []]);
      return await storage("readonly", (store) => store.getAllKeys(range)) as Pending[];
    },
  });
  const discard = useMutation({
    mutationFn: remove,
    onSuccess: () => client.invalidateQueries({ queryKey }),
  });
  const ask = useApiMutation(async (input: Draft | Pending) => {
    const retry = Array.isArray(input);
    let saved: Pending | undefined;
    try {
      if (!owner || (retry && input[0] !== owner)) throw new Error("Sign in as the owner to send an ask.");
      const { key, body } = retry ? await recover(input) : await save(owner, input);
      saved = key;
      const issue = await postAsk(body, owner);
      await remove(key);
      return issue;
    } catch (error) {
      // A refusal of a fresh payload proves it never committed. A retry might already have succeeded earlier.
      if (!retry && saved && error instanceof ApiError && (error.status === 400 || error.status === 413 || error.status === 404)) {
        await remove(saved);
        saved = undefined;
      }
      await client.invalidateQueries({ queryKey });
      throw error;
    } finally {
      if (!retry) {
        if (saved) input.sent();
        else input.failed();
      }
    }
  }, undefined, true, undefined, queryKey);
  return { ...ask, pending: sending ? [] : pending.data, discard, storageFailed: pending.isError, loading: session.isPending };
}
