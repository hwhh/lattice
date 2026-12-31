/**
 * What the UI sends to the API and gets back, field for field. The TypeScript server these shapes were inferred from is
 * gone; the Python API in lattice/api answers with the same shapes.
 */
import type { IssueStage, ReleaseQuestion, RunHistoryEntry, Stage } from "@/contract/dispatch";
import type { PHASES } from "@/contract/telemetry";
import type { Dependency, Issue, IssueView, Priority, Project, SkillName, Status } from "@/lib/domain/model";
import type { PlanSummary } from "@/lib/domain/planner-output";
import type { NextStep, RunClass, RunView } from "@/lib/domain/reasons";
import type { StoryEvent } from "@/lib/domain/story";
import type { AnsweredDecision, SpanNode, Tokens, Wait } from "@/lib/domain/trace";

/** How fresh the controller's last report is. */
type Liveness = "unknown" | "live" | "stale";
type ControllerState = "idle" | "running" | "usage-hold" | "paused" | "stopped";
export type LeafState = "running" | "queued" | "paused" | "needs-you" | "blocked" | "done";

/** A run's classified end, or a status derived from the queue ("status"), as one plain line. */
interface WorkReason extends Omit<RunView, "class"> {
  class: RunClass | "status";
}

/** Any issue as a work leaf: its state and reason from the queue, its PR and rework count from its runs. */
export interface WorkLeaf {
  identifier: string;
  title: string;
  stage: IssueStage | null;
  state: LeafState;
  reason: WorkReason;
  blockedBy: string[];
  pr: number | null;
  since: string;
  reworks: number;
}

export interface WorkLane {
  /** The root ask's identifier, or null for the Standalone lane. */
  identifier: string | null;
  title: string;
  done: number;
  total: number;
  leaves: WorkLeaf[];
  /** Leaf-to-leaf dependencies inside this lane, blocker first. */
  edges: { from: string; to: string }[];
}

/** A park's unanswered question, as the owner sees it. */
export type OpenQuestion = Pick<ReleaseQuestion, "q" | "options" | "recommendation">;

/** How much a park needs the owner: P0 needs them, P1 stopped, P3 waits on its own cause. P2 is a park Lattice's own decision answered. */
export type ParkPriority = "P0" | "P1" | "P3";

/** One parked leaf on the owner's desk: `claimId` is the latest released stage claim, the park the owner sees. */
interface DeskItem {
  identifier: string;
  claimId: string;
  title: string;
  stage: string;
  since: string;
  /** The raw park reason, for display only. */
  reason: string | null;
  priority: ParkPriority;
  /** The park's unanswered questions; absent when its stored result is not a questions record or they are answered. */
  questions?: OpenQuestion[];
  /** The root ask the item came from, for the card's from-line; null when the root is not an ask. */
  ask: { identifier: string; title: string } | null;
}

/** Parked leaves that need the same thing from the owner. */
export interface DeskGroup {
  key: string;
  kind: NextStep["kind"];
  action: string | null;
  cause: string;
  hint: string;
  items: DeskItem[];
}

/** A delivery merged in the last 24 h, for the Shipped today lane. */
interface ShippedItem {
  identifier: string;
  title: string;
  pr: number | null;
  at: string;
}

/** One root ask on Home: a change or a question, where it stands, and its parts' tally once it has been planned into parts. */
export interface AskRow {
  identifier: string;
  title: string;
  kind: "change" | "question";
  filedBy: "owner" | "agent";
  state: LeafState;
  stage: IssueStage | null;
  progress: { total: number; done: number; running: number; needsYou: number } | null;
  reason: WorkReason;
  pr: number | null;
  since: string;
}

/** `GET /api/work[?repo=]`. A repo scopes asks, lanes, desk, in-flight counts and shipped today; the rest stays global. */
export interface Work {
  asks: { open: AskRow[]; done: AskRow[] };
  /** The controller's latest report; null when it never reported. */
  controller: {
    state: ControllerState;
    reason: string | null;
    since: string;
    seenAt: string;
    push: boolean | null;
    current: { identifier: string; stage: IssueStage | null; phase: (typeof PHASES)[number] } | null;
  } | null;
  liveness: Liveness;
  /** The controller's state while it reports live. */
  pulse: ControllerState | "not-reporting";
  quota: { remainingPercent: number | null; holdUntil: string | null } | null;
  shippedToday: ShippedItem[];
  desk: DeskGroup[];
  stages: { name: Stage; paused: boolean; capacity: number; inFlight: number }[];
  lanes: WorkLane[];
}

/** A board issue with its work-view projection; `leaf` is null for a canceled issue. */
interface BoardIssue extends IssueView {
  /** The root conversation. Includes repairs and prerequisites filed for this work. */
  askId: string;
  parked: boolean;
  leaf: {
    state: LeafState;
    stage: IssueStage | null;
    reason: WorkReason;
    pr: number | null;
    blockedBy: string[];
    /** Claimed at least once, released or not. */
    claimed: boolean;
  } | null;
  /** How a canceled ask that agents worked on ended: Lattice closed it as failed, or the owner stopped it. Null for any other issue. */
  closed: "failed" | "stopped" | null;
}

/** `GET /api/projects/:key/board`: a project's issues, their dependencies, and linked issues in other projects. */
export interface Board {
  project: Project;
  issues: BoardIssue[];
  external: BoardIssue[];
  dependencies: Dependency[];
}

interface SimilarIssue {
  id: string;
  identifier: string;
  title: string;
  status: Status;
  ratio: number;
}

/**
 * `GET /api/issues/:ref`. The park fields are set only while a backlog issue's latest stage claim is an owner park;
 * `parkQuestions` is absent when that park's result is not an unanswered questions record.
 */
export interface IssueComment {
  id: string;
  issueId: string;
  authorRole: "owner" | "pm" | "auditor" | "planner" | "builder" | "verifier" | "system";
  author: string;
  kind: "comment" | "triage" | "closure" | "rebuttal";
  body: string;
  notifyPm: boolean;
  pmReviewedAt: string | null;
  createdAt: string;
  /** The message this one answers; null when it answers none. */
  replyTo: string | null;
  /** An owner's message still waiting for its one reply. */
  replyOwed: boolean;
  /** The one change a reply carries, made as it was stored; null when it carries none. */
  change: ReplyChange | null;
  /** A separate ask started from an answered conversation. */
  followup?: string | null;
}

/** What changed, in the part it names (the ask itself when it is not split), and when; null on a reply from before changes were made at once. */
export interface ReplyChange {
  part: string;
  direction: string;
  appliedAt: string | null;
}

export type IssueDetail = {
  issue: IssueView;
  project: Project;
  ancestors: IssueView[];
  children: IssueView[];
  blockers: IssueView[];
  dependents: IssueView[];
  similar: SimilarIssue[];
  parkQuestions?: ReleaseQuestion[];
  /** What the answer stage found for a question, with its citations; null when it has not answered. */
  answers: { answer: string; evidence: string[] }[] | null;
  comments?: IssueComment[];
} & ({ parkStage: string; parkReason: string | null; parkClaimId: string } | { parkStage?: undefined; parkReason?: undefined; parkClaimId?: undefined });

/** A leaf in a trace: a running leaf carries its active claim, so its live line can open that run. */
interface TraceLeaf extends WorkLeaf {
  claimId: string | null;
  /** A canceled issue: its state reads blocked and its reason "Canceled", and it is not a part left to do. */
  canceled: boolean;
}

/** A span as the trace serves it: a session carries what it cost at API rates, null when its model or counts leave the price unknown. */
type TraceSpan = Omit<SpanNode, "children"> & { costUsd?: number | null; children: TraceSpan[] };

interface TraceRun {
  id: string;
  stage: Stage;
  agent: string;
  state: RunHistoryEntry["state"];
  outcome: RunHistoryEntry["outcome"];
  nextStage: IssueStage | null;
  claimedAt: string;
  endedAt: string | null;
  durationMs: number;
  /** A verify run that is the live check (after the merge landed, or a parent's), not the verify before the merge. */
  liveCheck: boolean;
  view: RunView;
  completeness: "live" | "absent" | "partial" | "complete";
  tokens: Tokens | null;
  /** USD at API rates, summed over its sessions; null when any session (or all of them) cannot be priced. */
  costUsd: number | null;
  /** Summed over its sessions; null when no session reported turns. */
  turns: number | null;
  /** Distinct session models in start order. */
  models: string[];
  /** The agent's cleaned summary of the run; null when it left none. */
  said: string | null;
  spans: TraceSpan | null;
}

/** One open owner park in the thread's tree, answered against its own issue and claim. */
export interface TracePark {
  identifier: string;
  title: string;
  claimId: string;
  stage: Stage;
  step: NextStep;
  priority: ParkPriority;
  /** [] when its result is not a questions record. */
  questions: OpenQuestion[];
}

/** An answered park anywhere in the tree, with the issue it came from. */
interface TraceDecision extends AnsweredDecision {
  identifier: string;
  title: string;
}

/** What the planner wrote around its plan, and the critic's rounds. A stored value of the wrong type reads as null, false or []. */
interface PlanDisplay {
  /** The plan run it was read from. */
  runId: string;
  prose: string | null;
  /** The stored prose is cut short to fit. */
  proseCut: boolean;
  rounds: Record<string, unknown>[];
}

interface PlanChunk {
  id: string;
  title: string;
  depends: string[];
  demo: string | null;
  files: string[];
  size: string | null;
}

/** What an ask will do: its plan's summary, the scope an ask routed straight to build recorded, or a plan that could not be read. */
type TracePlan =
  | null
  | (PlanDisplay &
      (
        | (Omit<PlanSummary, "chunks"> & { criteria: { id: string; check: string }[]; chunks: PlanChunk[] })
        | { unreadable: true }
        | { scope: Pick<PlanSummary, "goal" | "doneWhen" | "outOfScope"> }
      ));

/** One Done-when item of the issue's own work: d1..dn, as the verifier numbers them. */
interface ProofRow {
  id: string;
  text: string;
  state: "met" | "unknown";
  scenarios?: {
    scenario: "ordinary" | "adverse";
    outcome: "pass" | "fail" | "untested";
    case?: string;
    check?: string;
    result?: string;
  }[];
  check: string | null;
  result: string | null;
}

/** How the issue's own current verify bears out its Done when (never a child's): met, one row per item; or a live check that parked, its reason and no rows (`criteria: []`). */
interface TraceProof {
  state: "met" | "failed";
  runId: string;
  reason: string | null;
  criteria: ProofRow[];
}

/** One row of a session's transcript: what the agent said, the tools it used (a name and an allowlisted one-line detail, never their input or output), or a notice that the rest was not kept. */
export type TranscriptRow = { kind: "text" | "truncated"; text: string } | { kind: "tool"; name: string; detail?: string };

/** `GET /api/issues/:ref/runs/:claim/transcript`: the owner's view of one run. */
export interface Transcript {
  claimId: string;
  stage: Stage;
  /** The run's claim is active and its lease has not elapsed: more rows may still arrive. */
  live: boolean;
  sessions: { id: string; name: string; status: "open" | "ok" | "error" | "interrupted"; rows: TranscriptRow[] }[];
}

/** How many of the parts passed a stage: `done` ran it, `skipped` passed it without running it. */
interface StageProgress {
  done: number;
  skipped: number;
  total: number;
}

export interface ExecutionSettings {
  scopeMode?: "auto" | "fixed";
  maxBlocks?: number;
  maxDepth?: number;
}

export interface PlanTimeline {
  scale: "single" | "multi" | "large" | "epic";
  totalBlocks: number;
  waves: string[][];
  estimatedMinutes: number;
  estimateDays: number;
  startDate: string;
  dueDate: string;
}

/** One repo of a finished ask as the ask page shows it: where its change is and how publishing it stands. `waiting` is for the repo before it; `kept` is a folder with no GitHub remote. */
export interface PublishRepo {
  name: string;
  branch: string | null;
  state: "unpublished" | "waiting" | "checks" | "fixing" | "publishing" | "published" | "stopped" | "kept";
  /** The pull request it is about, merged or not. The link is GitHub's address of that pull request and nothing else. */
  pr: { number: number; url: string } | null;
  /** Only the stop displayed here can be approved by this press. */
  parkClaimId?: string;
  /** Why it stopped, in the words Lattice wrote. */
  reason: string | null;
  /** Set when the stop is for the owner to approve a fix that changed files deciding the checks: pressing again approves them. */
  gateFiles: string[] | null;
  /** How many more files than `gateFiles` names the same press approves. */
  gateMore: number;
  /** The checks on main that were red after the merge. */
  mainChecks: string[];
  /** The first lines of the owner's own unpushed commits that the change was built on, which publishing sends too. */
  commits: string[];
  /** How many more of those commits there are than `commits` lists. */
  moreCommits: number;
  /** True where the start could not tell whether there are any, because GitHub could not be checked and the folder never fetched from it. */
  commitsUnknown: boolean;
  /** The short commit the branch holds, which a stop for the owner's approval of a CI change asks them to look at. */
  head: string;
  /** True where the owner stopped its publishing: what Lattice had already sent to GitHub is still there. */
  halted: boolean;
}

/** A finished ask's publishing: its repos, and the part to cancel to stop what is still running (null when nothing is open). */
export interface PublishCard {
  repos: PublishRepo[];
  stop: string | null;
}

/** `GET /api/issues/:ref/trace`: one issue's life on one time axis, and its tree when it has parts. Never a claim token or a raw run result. */
export interface Trace {
  issue: Issue & { resolvedAt: string | null };
  park: NextStep | null;
  parkClaimId: string | null;
  parks: TracePark[];
  decisions: TraceDecision[];
  plan: TracePlan;
  /** The issue's own current verify against its Done when; null when none is current, or its evidence cannot be read. */
  proof: TraceProof | null;
  /** Dependencies among the descendants, as among `children`: `issue` waits on `dependsOn`. A cycle between children is not an edge, it is `linked`. */
  edges: { issue: string; dependsOn: string }[];
  timeline?: PlanTimeline | null;
  /** The skill the issue runs, as its route recorded it: `forced` when the owner chose it. Null before routing or for an old record. */
  skill: { name: SkillName; forced: boolean } | null;
  /** One event per state change in the tree, oldest first. */
  story: StoryEvent[];
  /** The newest thing an agent said about the ask, by when its run finished. */
  said: string | null;
  /** Per stage, how many of the parts (the request itself when it has none) have passed it. */
  progress: { plan: StageProgress; build: StageProgress; verify: StageProgress; merge: StageProgress };
  waitingOnOwnerMs: number;
  /** `costUsd` sums the sessions priced at API rates (null when none is); `costPartial` is true when any session could not be priced. */
  effort: { runs: number; runMs: number; tokens: number; covered: number; of: number; costUsd: number | null; costPartial: boolean };
  prs: { number: number; url: string | null }[];
  /** The parts with runs of their own, in number order, canceled ones included. */
  runParts: { identifier: string; title: string }[];
  /** The owner's words, without the agreed scope a confirmed playback stamped above them. */
  words: string;
  agreedScope: string | null;
  /** A held claim is only worded live while this is live. */
  liveness: Liveness;
  project: Pick<Project, "key" | "name" | "color">;
  blockedBy: string[];
  ask: { identifier: string; title: string } | null;
  /** A finished ask that delivered to a branch: its repos, in the order it first delivered to them. Null for any other issue. */
  publish: PublishCard | null;
  /** The issue's own state and reason, as the work view would project it. */
  leaf: TraceLeaf;
  /** The issues above this one, the ask first and its parent last. */
  ancestors: { identifier: string; title: string }[];
  /** Whether the ask itself is split. A new prerequisite or repair leaves its own stages intact. */
  hasParts: boolean;
  /** Its direct parts, including groups, repairs and newly filed prerequisites, as the page lists them; `leaves` is every part at the bottom. */
  /** `linked`: the other children it is in a dependency cycle with. */
  children: (TraceLeaf & { linked: string[]; chunkId: string | null })[];
  leaves: TraceLeaf[];
  ring: { stage: IssueStage | null; state: "done" | "running" | "queued" };
  pr: number | null;
  now: string;
  /** Null when the issue's creation or end time cannot be read. */
  leadTimeMs: number | null;
  activeMs: number;
  neededOwner: number;
  tokens: Tokens | null;
  tokenCoverage: { covered: number; of: number };
  waits: Wait[];
  skewed: number;
  /** Clock order, oldest first. */
  runs: TraceRun[];
  /** The issue's latest claim by insertion, as the controller orders claims; not always the last of `runs` when the clock stepped back. */
  latestRunId: string | null;
}

interface IssueFields {
  title: string;
  description: string;
  status: Status;
  priority: Priority;
  assignee: string | null;
  estimateDays: number | null;
  startDate: string | null;
  dueDate: string | null;
}

/** `PATCH /api/issues/:ref`. */
export interface UpdateIssueInput extends Partial<IssueFields> {
  parentId?: string | null;
  /** With `status: "todo"` (and optionally `description`): a reply to the park this claim made, refused if the ask is no longer parked by it. */
  parkClaimId?: string;
  /** Alone: pause (`true`) or resume (`false`) a root ask. The server refuses a repeat with 409. */
  paused?: boolean;
}

/** `retried` sent it back; `changed`: it is no longer parked by the claim the owner saw. */
type RetryOutcome = "retried" | "changed" | "not-eligible";

/** The body of `POST /api/issues/retry`. */
export interface RetryRequest {
  items: { id: string; claimId: string }[];
}

/** The body of `PATCH /api/stages`; with no `stage` it covers every stage. */
export interface StagePauseInput {
  stage?: Stage;
  paused: boolean;
}

/** `POST /api/issues/retry`. */
export interface Retried {
  results: { id: string; outcome: RetryOutcome }[];
}

export type Difficulty = "low" | "medium" | "high" | "xhigh" | "max";
/** One difficulty's Claude model (an alias or a pinned id) and thinking level, as `GET /api/models` lists it. A damaged tier (its stored row is missing or invalid) has null for both. */
export interface ModelTier {
  difficulty: Difficulty;
  model: string | null;
  effort: string | null;
}
/** What `PATCH /api/models` takes: both values, so a damaged tier is repaired by one write. */
export interface ModelTierInput {
  difficulty: Difficulty;
  model: string;
  effort: string;
}
export interface Models {
  tiers: ModelTier[];
  aliases: string[];
  efforts: string[];
}

export type ExecutorProvider = "claude" | "codex" | "antigravity" | "ollama";

export type ExecutorConfig = {
  family: string;
  enabled: boolean;
  models: string[];
} & (
  | { provider: "claude"; tiers: ModelTier[] }
  | { provider: "codex" | "antigravity" | "ollama"; tiers: ModelTierInput[] }
);

export interface Executors {
  executors: ExecutorConfig[];
  efforts: string[];
}

export interface ExecutorPatchInput {
  provider: ExecutorProvider;
  difficulty?: Difficulty;
  model?: string;
  effort?: string;
  enabled?: boolean;
}
