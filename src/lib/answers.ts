import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { z } from "zod";
import { type AnswerRequest, type RunHistoryEntry } from "@/contract/dispatch";
import { ApiError, request, useApiMutation, type Trace } from "@/lib/api";
import { draftKey, store, unstore, useStored } from "@/lib/stored";

export interface QuestionAnswer {
  answer: string;
  evidence: string[];
}

export interface AnswerRecord {
  answers: QuestionAnswer[];
  followup: string | null;
}

const answeredResult = z.object({
  verdict: z.literal("answered"),
  answers: z.array(z.object({ answer: z.string().min(1), evidence: z.array(z.string().min(1)).default([]) })),
  followup: z.string().nullish(),
});

/**
 * The answers (text and the cites the oracle recorded) and optional recommended follow-up of the latest completed `answer`-stage run.
 * Null unless that run's result is `{verdict: "answered", answers: [{answer, evidence}]}`: an unanswered verdict, a park or a malformed
 * result shows nothing.
 */
export function questionAnswers(runs: readonly RunHistoryEntry[] | undefined): AnswerRecord | null {
  const latest = (runs ?? [])
    .filter((run) => run.stage === "answer" && run.state === "completed")
    .sort((a, b) => Date.parse(b.claimedAt) - Date.parse(a.claimedAt))[0];
  const parsed = answeredResult.safeParse(latest?.result);
  if (!parsed.success || parsed.data.answers.length === 0) return null;
  return {
    answers: parsed.data.answers.map(({ answer, evidence }) => ({ answer, evidence })),
    followup: parsed.data.followup?.trim() || null,
  };
}

/**
 * What the form would send: every answer, trimmed, and only once each question has one. The server takes a partial
 * answer and then refuses the rest as already_answered, and the questions are hidden once any answer exists.
 */
export function answerDraft(questions: readonly unknown[], texts: readonly string[]): { canSubmit: boolean; body: AnswerRequest["answers"] } {
  const body = questions.map((_, index) => ({ index, answer: (texts[index] ?? "").trim() }));
  const canSubmit = body.length > 0 && body.every(({ answer }) => answer !== "");
  return { canSubmit, body: canSubmit ? body : [] };
}

const answersPrefix = (ref: string) => `${draftKey(ref)}.answer.`;
const answerKey = (ref: string, claimId: string) => answersPrefix(ref) + claimId;

/** What the owner has picked and typed for one park and not yet sent; a stored value of any other shape reads as nothing. */
const parkDraft = z.object({ picks: z.array(z.number().int().nullable()), texts: z.array(z.string()), other: z.string(), open: z.boolean() }).partial();
type ParkDraft = z.infer<typeof parkDraft>;

function readDraft(raw: string | null): ParkDraft {
  if (!raw) return {};
  try {
    return parkDraft.safeParse(JSON.parse(raw)).data ?? {};
  } catch {
    return {};
  }
}

/** The draft of the park's answers, kept in this browser, and the write that changes part of it. */
export function useParkDraft(ref: string, claimId: string): [ParkDraft, (change: ParkDraft) => void] {
  const key = answerKey(ref, claimId);
  const draft = readDraft(useStored(key));
  return [draft, (change) => store(key, JSON.stringify({ ...draft, ...change }))];
}

/** A draft lasts as long as its park is open: answered elsewhere, sent back or stopped, it goes once the ask is seen again. */
export function dropClosedDrafts({ issue, runParts, parks }: Trace) {
  const open = new Set(parks.map((park) => answerKey(park.identifier, park.claimId)));
  for (const { identifier } of [issue, ...runParts]) unstore(answersPrefix(identifier), open);
}

const ANSWER_ERRORS: Record<string, string> = {
  stale_run: "This issue has moved on since these questions were asked. Reload to see where it is now.",
  already_answered: "These questions were already answered differently.",
  not_needs_input: "This run did not park with questions.",
};

/** The inline message for a refused answer. A refused answer is not retried: the owner re-reads the issue first. */
export function answerError(error: Error | null): { message: string; retry: false } | null {
  if (!error) return null;
  const known = error instanceof ApiError && error.status === 409 ? ANSWER_ERRORS[error.code] : undefined;
  return { message: known ?? error.message, retry: false };
}

/** Whether the server refused the answer for good (a 409): only then is the card locked. A 401, network error or 5xx keeps the same park open, so it may be retried. */
const isRefused = (error: unknown): error is ApiError => error instanceof ApiError && error.status === 409;

const refusalKey = (ref: string, claimId: string) => ["answer-refusal", ref, claimId] as const;

export function useAnswerRefusal(ref: string, claimId: string) {
  return useQuery<ApiError>({ queryKey: refusalKey(ref, claimId), queryFn: skipToken, gcTime: Infinity }).data;
}

export function useAnswer() {
  const client = useQueryClient();
  return useApiMutation(async ({ ref, claimId, answers }: { ref: string; claimId: string; answers: AnswerRequest["answers"] }) => {
    const key = refusalKey(ref, claimId);
    const refusal = client.getQueryData<ApiError>(key);
    if (refusal) throw refusal;
    try {
      const saved = await request<{ replayed: boolean }>(`/issues/${ref}/answers`, { method: "POST", body: { claimId, answers } satisfies AnswerRequest });
      store(answerKey(ref, claimId), "");
      return saved;
    } catch (error) {
      // Every view of this claim shares its terminal refusal, even if the submitting form unmounted.
      if (isRefused(error)) client.setQueryData(key, error);
      throw error;
    }
  }, undefined, true);
}
