import { z } from "zod";

/** Stages, runs and park questions as the API returns them, and the schema the UI parses a parked run's result with. */

const STAGES = ["plan", "build", "verify", "merge", "answer"] as const;
export type Stage = (typeof STAGES)[number];

export const stage = z.enum(STAGES);

/**
 * Every stage an issue can rest at: the dispatch stages plus `close`, where the parent of a published
 * plan waits until its children resolve. `close` is never claimed or paused, and issues cannot be created at it.
 */
const ISSUE_STAGES = [...STAGES, "close"] as const;
export type IssueStage = (typeof ISSUE_STAGES)[number];

const issueStage = z.enum(ISSUE_STAGES);

const MAX_RESULT_BYTES = 64 * 1024;

/** Generic JSON result payload, bounded by UTF-8 byte size rather than character count. */
const result = z.unknown().check((ctx) => {
  let serialized: string;
  try {
    serialized = JSON.stringify(ctx.value);
  } catch {
    ctx.issues.push({ code: "custom", message: "result must be JSON-serializable", input: ctx.value });
    return;
  }
  if (serialized === undefined) {
    ctx.issues.push({ code: "custom", message: "result must be JSON-serializable", input: ctx.value });
    return;
  }
  if (Buffer.byteLength(serialized, "utf8") > MAX_RESULT_BYTES) {
    ctx.issues.push({ code: "custom", message: `result must be at most ${MAX_RESULT_BYTES} bytes`, input: ctx.value });
  }
});

/** Stage claims take at most this many at once per stage and repo; merge always takes one. */
const MAX_STAGE_CAPACITY = 8;

const MAX_RELEASE_QUESTIONS = 5;
const MAX_QUESTION_CHARS = 4000;
const MAX_QUESTION_OPTIONS = 3;
const MAX_OPTION_CHARS = 300;
const MAX_RECOMMENDATION_CHARS = 300;
const MAX_ANSWER_CHARS = 2000;

/** One question a parked run asks the owner. */
const releaseQuestion = z.strictObject({
  q: z.string().trim().min(1).max(MAX_QUESTION_CHARS),
  options: z.array(z.string().trim().min(1).max(MAX_OPTION_CHARS)).max(MAX_QUESTION_OPTIONS),
  recommendation: z.string().trim().max(MAX_RECOMMENDATION_CHARS),
  blocking: z.boolean(),
});
export type ReleaseQuestion = z.infer<typeof releaseQuestion>;

const releaseQuestions = z.array(releaseQuestion).min(1).max(MAX_RELEASE_QUESTIONS);

const answer = z.strictObject({
  index: z.number().int().min(0).max(MAX_RELEASE_QUESTIONS - 1),
  answer: z.string().trim().min(1).max(MAX_ANSWER_CHARS),
});
const answers = z
  .array(answer)
  .min(1)
  .max(MAX_RELEASE_QUESTIONS)
  .check((ctx) => {
    if (new Set(ctx.value.map((item) => item.index)).size !== ctx.value.length) {
      ctx.issues.push({ code: "custom", message: "answer indexes must be unique", input: ctx.value });
    }
  });

const answeredBy = z.enum(["owner", "oracle"]);
const evidenceItem = z.strictObject({
  index: z.number().int().min(0).max(MAX_RELEASE_QUESTIONS - 1),
  cites: z.array(z.string().trim().min(1).max(500)).min(1).max(5),
});
const evidence = z.array(evidenceItem).max(MAX_RELEASE_QUESTIONS);
/** The oracle's answers an owner replaced, kept beside the owner's. */
const overridden = z.strictObject({ answers, evidence, answeredAt: z.iso.datetime() });

/** POST /api/issues/:issueId/answers: answers to the questions the run `claimId` parked with. */
export const answerRequest = z.strictObject({ claimId: z.string().min(1).max(64), answers });
export type AnswerRequest = z.infer<typeof answerRequest>;

/** A failed live check's admitted findings, kept for the change fix forward files: those that fit and how many did not. */
const keptFindings = z.strictObject({ listed: z.array(z.string().min(1).max(1000)).max(100), omitted: z.number().int().min(0) });

/** A parked run's stored result: its questions, then the owner's answers once given, and the owner's direction when they redirected it. Bounded like any result. */
export const questionsRecord = z
  .strictObject({ questions: releaseQuestions, blocked: result.optional(), answers: answers.optional(), answeredAt: z.iso.datetime().optional(), answeredBy: answeredBy.optional(), evidence: evidence.optional(), overridden: overridden.optional(), findings: keptFindings.optional(), redirect: z.string().min(1).max(2000).optional() })
  .check((ctx) => {
    if (!result.safeParse(ctx.value).success) {
      ctx.issues.push({ code: "custom", message: `the record must be at most ${MAX_RESULT_BYTES} bytes as JSON`, input: ctx.value });
    }
  });

/** How a released run ended: `owner` is a park, the owner's to resolve; `retry` a failure the queue retries; `usage` did no work; `blocked` filed its prerequisite; `wait` is requeued with a code, never a park. */
const RELEASE_KINDS = ["retry", "owner", "usage", "blocked", "wait"] as const;

const runState = z.enum(["active", "completed", "released", "expired", "revoked"]);

const MODEL_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const MAX_RUN_MODELS = 8;
const tokenCount = z.number().int().min(0);

/** GET /api/issues/:issueId/runs. No `token` field: an unrecognized key fails strictObject. */
const runAssignment = z.strictObject({
  sourceIssue: z.string(),
  planRun: z.string(),
  planIssue: z.string(),
  published: z.strictObject({ issue: z.string(), run: z.string(), chunk: z.string() }).nullable(),
  filed: z.strictObject({ title: z.string(), description: z.string() }).nullable(),
  github: z.string(),
  projectGoal: z.strictObject({ path: z.string(), commit: z.string(), available: z.boolean() }).nullable(),
});

export const runHistoryEntry = z.strictObject({
  assignment: runAssignment.optional(),
  id: z.string().min(1),
  issueId: z.string().min(1),
  stage,
  agent: z.string().min(1),
  state: runState,
  outcome: z.enum(["advanced", "done"]).nullable(),
  nextStage: issueStage.nullable(),
  endReason: z.string().nullable(),
  /** Released runs only: how the run ended, and on owner, wait and blocked runs why. */
  kind: z.enum(RELEASE_KINDS).nullable(),
  code: z.string().nullable(),
  /** A wait only: when the agent's next claim sent the issue back to Todo. */
  requeuedAt: z.iso.datetime().nullable().optional(),
  result: result.nullable(),
  claimedAt: z.iso.datetime(),
  endedAt: z.iso.datetime().nullable(),
  /** Distinct session models in start order. Copied from sessionAttrs.model in telemetry.ts, which this module may not import. */
  models: z.array(z.string().regex(MODEL_NAME)).max(MAX_RUN_MODELS).optional(),
  /** Summed session tokens; null without a session or when any session lacks a counter. */
  tokens: z
    .strictObject({ input: tokenCount, output: tokenCount, cacheRead: tokenCount, cacheCreation: tokenCount })
    .nullable()
    .optional(),
});
export type RunHistoryEntry = z.infer<typeof runHistoryEntry>;

/** A completed build→plan run that admitted a hand-written ask to planning: not a replan. */
export const isIntake = (run: Pick<RunHistoryEntry, "stage" | "nextStage" | "result">) =>
  run.stage === "build" && run.nextStage === "plan" && (run.result as { trigger?: unknown } | null)?.trigger === "intake";

/** The commit a merge run landed, or null: a run merged only when its result holds one, wherever it went next. A branch update holds none. */
export const mergeCommit = (run: Pick<RunHistoryEntry, "stage" | "state" | "result">): string | null => {
  const commit = run.stage === "merge" && run.state === "completed" ? (run.result as { merge?: unknown } | null)?.merge : undefined;
  return typeof commit === "string" && commit ? commit : null;
};

/** A stage's pause and capacity, as `GET` and `PATCH /api/stages` return them. */
export const stageStatus = z.strictObject({ stage, paused: z.boolean(), capacity: z.number().int().min(1).max(MAX_STAGE_CAPACITY) });
export type StageStatus = z.infer<typeof stageStatus>;
