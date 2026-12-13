import { isIntake, mergeCommit, questionsRecord, type RunHistoryEntry } from "@/contract/dispatch";
import { parsePlanFence } from "./planner-output";
import { runOutcome } from "./reasons";
import { firstSentence } from "./story";

interface RunDescription {
  id: string;
  stage: string;
  /** "build → verify", "merge → done", or just the stage while a run has no outcome. */
  transition: string;
  agent: string;
  state: RunHistoryEntry["state"];
  outcome: RunHistoryEntry["outcome"];
  endReason: string | null;
  duration: string;
  /** Pretty-printed result JSON, or null when the run reported none. */
  result: string | null;
  /** The run's pull request number. */
  pr: { number: number } | null;
  /** The verify run's verdict, when it is one the verify schema defines. */
  verdict: Verdict | null;
  /** The well-typed parts of a verify run's gate, evidence and tests. */
  proof: Proof | null;
  /** The agent session that built this run, from a completed or blocked result. */
  sessionId: string | null;
  /** The run in one sentence from its result: what it opened, checked, merged, answered or asked. Made by code, never taken from the agent's own words. */
  summary: string;
  /** What the agent said it did: its own plain summary, cleaned as the server does, or null when it gave none usable. */
  said: string | null;
  /** A build result's lines changed, when it records them. */
  linesChanged: { additions: number; deletions: number } | null;
}

const VERDICTS = ["verified", "rework", "needs-input", "infra-block", "blocked"] as const;
type Verdict = (typeof VERDICTS)[number];

export interface Proof {
  gate?: Record<string, unknown>;
  evidence?: Record<string, unknown>[];
  tests?: Record<string, unknown>[];
}

const PROOF_CAP = 50;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function describePr(result: unknown): RunDescription["pr"] {
  if (!isRecord(result)) return null;
  const source = isRecord(result.context) && "pr" in result.context ? result.context : result;
  const number = source.pr;
  if (typeof number !== "number" || !Number.isSafeInteger(number) || number <= 0) return null;
  return { number };
}

const isVerdict = (value: unknown): value is Verdict => VERDICTS.some((verdict) => verdict === value);

function describeProof(output: Record<string, unknown>): Proof | null {
  const proof: Proof = {};
  if ("gate" in output) proof.gate = isRecord(output.gate) ? output.gate : {};
  for (const key of ["evidence", "tests"] as const) {
    const items = output[key];
    if (Array.isArray(items) && items.every(isRecord)) proof[key] = items.slice(0, PROOF_CAP);
  }
  return Object.keys(proof).length > 0 ? proof : null;
}

export function hasPassingEvidence(run: Pick<RunDescription, "verdict" | "proof" | "state">): boolean {
  if (run.state !== "completed" || run.verdict !== "verified" || !run.proof) return false;
  if (run.proof.gate) return run.proof.gate.exit === 0;
  return run.proof.evidence?.some(({ check, result }) =>
    typeof check === "string" && check.trim().length > 0 && typeof result === "string" && result.trim().length > 0) ?? false;
}

function describeSession(result: Record<string, unknown>): string | null {
  const id = result.sessionId ?? (isRecord(result.blocked) ? result.blocked.sessionId : null);
  return typeof id === "string" ? id : null;
}

const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;
const lines = (value: unknown) => {
  if (!isRecord(value)) return null;
  const { additions, deletions } = value;
  const valid = (n: unknown): n is number => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
  return valid(additions) && valid(deletions) ? { additions, deletions } : null;
};

/** `linesChanged: { additions, deletions }` on the result, its output or its context. */
function describeLines(result: unknown): RunDescription["linesChanged"] {
  if (!isRecord(result)) return null;
  return lines(result.linesChanged) ?? (isRecord(result.output) ? lines(result.output.linesChanged) : null) ?? (isRecord(result.context) ? lines(result.context.linesChanged) : null);
}

type QuestionsRecord = ReturnType<typeof questionsRecord.parse>;

function answerAuthor(record: QuestionsRecord, answer: NonNullable<QuestionsRecord["answers"]>[number]): "oracle" | "owner" {
  const retained = record.overridden?.answers.some((prior) => prior.index === answer.index && prior.answer === answer.answer);
  return record.answeredBy === "oracle" || retained ? "oracle" : "owner";
}

/** An owner park's questions, or the answer given to them. */
function parkSummary(run: RunHistoryEntry): string {
  const record = questionsRecord.safeParse(run.result);
  if (!record.success || record.data.questions.length === 0) return runOutcome(run);
  const { questions, answers } = record.data;
  if (answers && answers.length > 0) return `${answerAuthor(record.data, answers[0]) === "oracle" ? "The oracle" : "You"} answered: "${firstSentence(answers[0].answer, 120)}"`;
  return `Asked you${questions.length > 1 ? ` ${questions.length} questions` : ""}: ${firstSentence(questions[0].q, 120)}`;
}

function summarize(run: RunHistoryEntry, pr: RunDescription["pr"], linesChanged: RunDescription["linesChanged"]): string {
  if (run.state === "active") return "Still running";
  if (run.kind === "owner") return parkSummary(run);
  if (run.state !== "completed") return runOutcome(run);
  const result = run.result;
  if (!isRecord(result)) return "No result recorded";
  switch (run.stage) {
    case "build": {
      if (run.nextStage === "plan") return isIntake(run) ? "Sent the ask to the planner" : typeof result.reason === "string" ? `Asked for a re-plan: ${firstSentence(result.reason)}` : "Asked for a re-plan";
      if (!pr) return "Built, no PR opened";
      return `PR #${pr.number} opened${linesChanged ? ` · +${linesChanged.additions} −${linesChanged.deletions} lines` : ""}`;
    }
    case "verify": {
      if (run.nextStage === "verify") return "The PR head moved, so it is verified again";
      const output = isRecord(result.output) ? result.output : null;
      if (output?.verdict === "verified") {
        const proof = describeProof(output);
        return hasPassingEvidence({ verdict: "verified", proof, state: run.state }) ? "Verified by the recorded checks" : "Verification unconfirmed";
      }
      if (output?.verdict !== "rework") return "No proof recorded";
      const first: unknown = Array.isArray(output.findings) ? output.findings[0] : undefined;
      const claim = isRecord(first) ? first.claim : undefined;
      return typeof claim === "string" && claim.trim() ? `Sent back · ${firstSentence(claim)}` : "Sent back by the verifier";
    }
    case "merge": {
      const commit = mergeCommit(run);
      if (commit) return `Merged at ${commit.slice(0, 7)}`;
      const reason: unknown = Array.isArray(result.reasons) ? result.reasons[0] : undefined;
      return typeof reason === "string" && reason.trim() ? `Not merged: ${firstSentence(reason)}` : "Sent back by the merge step";
    }
    case "answer": {
      const answers = Array.isArray(result.answers) ? result.answers.filter(isRecord) : [];
      const answer = answers[0]?.answer;
      if (typeof answer !== "string" || !answer.trim()) return "No answer recorded";
      const cites = answers.reduce((sum, item) => sum + (Array.isArray(item.evidence) ? item.evidence.length : 0), 0);
      return `${firstSentence(answer)} · ${count(cites, "citation", "citations")}`;
    }
    case "plan": {
      if (run.nextStage === "close" && Array.isArray(result.chunks)) return `Planned ${count(result.chunks.length, "part", "parts")}`;
      if (typeof result.plan === "string") {
        const plan = parsePlanFence(result.plan);
        return plan ? `Planned ${count(plan.chunks.length, "part", "parts")}` : "Planned; the plan could not be read";
      }
      const goal = isRecord(result.scope) ? result.scope.goal : undefined;
      return typeof goal === "string" && goal.trim() ? `Scoped as one PR: ${firstSentence(goal)}` : "No plan recorded";
    }
  }
}

/** What the agent said, as the queue stored it (cleaned on the way in). A merge run copies verify's output, so only the agent stages count. */
function describeSaid(run: RunHistoryEntry): string | null {
  const result: unknown = run.result;
  if (!isRecord(result) || !["plan", "build", "verify", "answer"].includes(run.stage)) return null;
  const holder = run.stage === "build" || run.stage === "verify" ? result.output : result;
  const value = isRecord(holder) ? holder.summary : undefined;
  return typeof value === "string" ? value : null;
}

export function formatDuration(ms: number): string {
  const total = Math.floor(ms / 1000);
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${minutes}m`;
  if (minutes > 0) return `${minutes}m ${seconds}s`;
  return `${seconds}s`;
}

interface RunInterval {
  startMs: number;
  /** Null when the run has no measurable end: not active and never ended, or an unparsable time. */
  endMs: number | null;
  /** The end preceded the start; `endMs` is clamped to `startMs`. */
  skewed: boolean;
}

/** Where a run sits on the clock: an active run ends at `now`, an ended one at `endedAt`. The one place that clamps. */
function runInterval(run: Pick<RunHistoryEntry, "state" | "claimedAt" | "endedAt">, now: number): RunInterval {
  const startMs = Date.parse(run.claimedAt);
  const end = run.endedAt ? Date.parse(run.endedAt) : run.state === "active" ? now : NaN;
  if (!Number.isFinite(startMs) || !Number.isFinite(end)) return { startMs, endMs: null, skewed: false };
  return { startMs, endMs: Math.max(startMs, end), skewed: end < startMs };
}

function duration(run: RunHistoryEntry, now: number): string {
  const { startMs, endMs } = runInterval(run, now);
  return endMs === null ? "—" : formatDuration(endMs - startMs);
}

export function describeRun(run: RunHistoryEntry, now: number = Date.now()): RunDescription {
  const result: unknown = run.result;
  // Only a verify run's output is a verdict: a merge-stage rework run stores the verify output as its own result.output.
  const output = run.stage === "verify" && isRecord(result) && isRecord(result.output) ? result.output : null;
  const target = run.outcome === "done" ? "done" : run.nextStage;
  const pr = describePr(run.result);
  const linesChanged = describeLines(run.result);
  return {
    id: run.id,
    stage: run.stage,
    transition: target ? `${run.stage} → ${target}` : run.stage,
    agent: run.agent,
    state: run.state,
    outcome: run.outcome,
    endReason: run.endReason,
    duration: duration(run, now),
    result: run.result == null ? null : JSON.stringify(run.result, null, 2),
    pr,
    verdict: output && isVerdict(output.verdict) ? output.verdict : null,
    proof: output ? describeProof(output) : null,
    sessionId: isRecord(result) ? describeSession(result) : null,
    summary: summarize(run, pr, linesChanged),
    said: describeSaid(run),
    linesChanged,
  };
}
