import { isIntake, mergeCommit, questionsRecord, type IssueStage, type RunHistoryEntry } from "@/contract/dispatch";

/** What an agent at each stage is doing, for status lines such as "Agent working · verifying". */
export const STAGE_VERBS: Record<IssueStage, string> = { plan: "planning", build: "building", verify: "verifying", merge: "merging", answer: "answering", close: "closing" };

export type RunClass = "needs-you" | "rework" | "replan" | "usage-hold" | "infra" | "progress" | "interrupted" | "closed";

/** A run's end in plain English: what happened and, when the owner must act, what to do. */
export interface RunView {
  class: RunClass;
  label: string;
  action: string | null;
  question?: string;
}

type RunInput = Pick<RunHistoryEntry, "state" | "stage" | "outcome" | "nextStage" | "endReason" | "kind" | "code" | "result">;

const MAX_LABEL = 120;
const MAX_QUESTION = 200;

/** Own-property lookup, so a code like `constructor` cannot resolve to an Object.prototype member. */
const own = <T>(table: Record<string, T>, key: string): T | undefined => (Object.hasOwn(table, key) ? table[key] : undefined);

const EDIT = "Edit description";
const ANSWER = "Answer";
const PLAN_AGAIN = "Plan again";
const INVESTIGATE = "Investigate";

/** The code an owner park was stored with, as [label, action]. */
const PARK_CODES: Record<string, [string, string]> = {
  "planning-blocked:output": ["Planner failed twice · bad output", PLAN_AGAIN],
  "planning-blocked:critic": ["Planner failed twice · critic review", PLAN_AGAIN],
  "planning-blocked:admission": ["needs your call before agents plan it", EDIT],
  "planning-blocked:needs-input": ["planner has a question", ANSWER],
  "planning-blocked": ["planning was blocked", EDIT],
  "needs-input": ["agent has a question", ANSWER],
  refused: ["blocker refused", ANSWER],
  blocked: ["blocked with no evidenced prerequisite", ANSWER],
  stuck: ["could not finish this part", ANSWER],
  "replan-refused": ["replan refused", INVESTIGATE],
  "plan-changed": ["plan changed since the build", INVESTIGATE],
  "no-build-record": ["build record missing", INVESTIGATE],
  "no-verify-record": ["verify record missing", INVESTIGATE],
  "already-published": ["plan was already published", INVESTIGATE],
  "parent-no-done-when": ["its published plan has no usable done_when", INVESTIGATE],
  "depth-cap": ["plan depth cap reached", "Split the ask"],
  unanswered: ["the question could not be answered with citations", ANSWER],
  "complete-body-invalid": ["result was rejected", INVESTIGATE],
  "stale-base": ["its branch does not contain the latest main", INVESTIGATE],
  "run-cap": ["made no progress", INVESTIGATE],
  "turn-ceiling": ["used all its turns twice", "Split the ask"],
  "repo-not-live": ["its repo is not live", INVESTIGATE],
  "pr-identity": ["PR does not match its branch", "Review PR"],
  "pr-closed": ["PR was closed", "Review PR"],
  "head-moved": ["PR head moved during merge", "Review PR"],
  "full-ci-not-green": ["CI is not green", "Check CI"],
  "disk-full": ["waiting for disk space", "Free disk space"],
  "checks-timeout": ["checks timed out", "Check CI"],
  "main-red": ["main went red after the merge", "Check CI"],
  "too-many-threads": ["too many open review threads", "Review PR"],
  "ready-owner": ["PR needs an owner decision", "Review PR"],
  "approve-merge": ["Approve merge", ANSWER],
};

// Built on first use: Firefox 111-124 has no Intl.Segmenter, and a module-scope `new` would crash every page that imports this file.
let graphemes: Intl.Segmenter | undefined;

/** The first `max` user-perceived characters of `text`, so a cut never splits a surrogate pair, ZWJ sequence, flag or combining mark. Without Intl.Segmenter it cuts on code points. */
export const truncate = (text: string, max: number) => {
  if (typeof Intl.Segmenter !== "function") return Array.from(text).slice(0, max).join("");
  graphemes ??= new Intl.Segmenter(undefined, { granularity: "grapheme" });
  let out = "";
  let count = 0;
  for (const { segment } of graphemes.segment(text)) {
    if (count++ === max) break;
    out += segment;
  }
  return out;
};

/** One line of plain text: ANSI colour codes are dropped, then control characters and whitespace runs become one space, then cut to `max`. */
const clean = (text: string, max = MAX_LABEL) => truncate(text.replace(/\u001b\[[0-?]*[ -/]*[@-~]/g, "").replace(/[\s\p{Cc}]+/gu, " ").trim(), max);

const view = (cls: RunClass, label: string, action: string | null = null, question?: string): RunView =>
  question ? { class: cls, label: clean(label), action, question } : { class: cls, label: clean(label), action };

/** A completed run, by the transition it made. */
function completed(run: RunInput): RunView {
  if (run.stage === "build" && run.nextStage === "plan") {
    if (isIntake(run)) return view("progress", "Sent to planner");
    return view("replan", "Replanning");
  }
  if (run.stage === "plan") return view("progress", run.nextStage === "build" ? "Scoped" : "Planned");
  if (run.nextStage === "build") return view("rework", "Sent back to build");
  if (run.stage === "build") return view("progress", "PR opened");
  if (mergeCommit(run)) return view("progress", "Merged");
  if (run.stage === "answer") return view("progress", "Answered");
  if (run.stage === "verify") return view("progress", run.nextStage === "verify" ? "Head moved, verifying again" : "Verified");
  return view("progress", run.nextStage ? `Moved to ${run.nextStage}` : "Done");
}

/** An owner park: its code names the cause; an unanswered stored question makes the action Answer and is quoted. Else its reason as written. */
function owner(run: RunInput): RunView {
  if (run.code === "closed") return view("closed", "Closed as failed");
  const known = run.code === null ? undefined : own(PARK_CODES, run.code);
  const record = questionsRecord.safeParse(run.result);
  if (record.success && !record.data.answers) {
    const { questions } = record.data;
    return view("needs-you", `Needs you · ${known?.[0] ?? "has a question"}`, ANSWER, clean((questions.find((q) => q.blocking) ?? questions[0]).q, MAX_QUESTION));
  }
  if (known) return view("needs-you", `Needs you · ${known[0]}`, known[1]);
  return view("needs-you", `Needs you · ${clean(run.endReason ?? "") || "parked"}`, INVESTIGATE);
}

/** Classifies how a stage run ended from its state, kind, code and result; the reason is shown, never read. Never throws. */
function classifyRun(run: RunInput): RunView {
  if (run.state === "active") return view("progress", "Running");
  if (run.state === "expired") return view("interrupted", "Lease expired");
  if (run.state === "revoked") return view("interrupted", `Revoked · ${clean(run.endReason ?? "") || "no reason"}`);
  if (run.state === "completed") return completed(run);
  if (run.kind === "owner") return owner(run);
  if (run.kind === "usage") {
    const reason = clean(run.endReason ?? "");
    return view("usage-hold", !reason || reason.startsWith("usage") ? "Usage hold" : `Waiting · ${reason}`);
  }
  if (run.kind === "blocked") return view("progress", "Blocked · waiting on a prerequisite");
  if (run.kind === "wait") return view("progress", `Waiting · ${run.code ?? "unknown"}`);
  return view("infra", run.endReason ?? "");
}

/** A run's end in the owner's words: the label without its "Needs you · " lead, first letter capitalised. */
export function runOutcome(run: RunInput): string {
  return viewOutcome(classifyRun(run));
}

/** A live check's end: a send-back or a park reads as a failed live check, never as the change being done. */
export function liveCheckOutcome(view: Pick<RunView, "class" | "label">): string {
  return view.class === "rework" || view.class === "needs-you" ? `Live check failed · ${viewOutcome(view)}` : viewOutcome(view);
}

/** `runOutcome` for a run whose end is already classified, such as a trace run. */
export function viewOutcome(view: Pick<RunView, "label">): string {
  const label = view.label.replace(/^Needs you · /, "");
  return label.charAt(0).toUpperCase() + label.slice(1);
}

export type NextStep =
  | { kind: "edit"; action: "Edit description" | "Answer"; cause: string; hint: string; question?: string }
  | { kind: "send-back"; action: string; cause: string; hint: string }
  | { kind: "stuck"; cause: string; hint: string; question?: string };

/** The hint of an approve-merge Answer step; the callout shows its form and no description editor, which would only change a finished build. */
const APPROVE_HINT = "Answer \"approve\" to merge at the head the question names. Any other answer parks it again, quoting your answer.";

/** Whether the park callout's Edit description opens the description editor. An approve-merge park does not, since sending a finished build back would only stop it again. */
export const opensEditor = (step: (Pick<NextStep, "kind"> & { hint?: string }) | null): boolean =>
  step?.kind === "edit" && step.hint !== APPROVE_HINT;
