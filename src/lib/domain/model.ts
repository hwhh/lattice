import type { IssueStage } from "@/contract/dispatch";

export const STATUSES = ["backlog", "todo", "in_progress", "in_review", "done", "canceled"] as const;
export type Status = (typeof STATUSES)[number];

const RESOLVED_STATUSES: readonly Status[] = ["done", "canceled"];
export const isResolvedStatus = (status: Status) => RESOLVED_STATUSES.includes(status);

export const STATUS_LABELS: Record<Status, string> = {
  backlog: "Backlog",
  todo: "Todo",
  in_progress: "In Progress",
  in_review: "In Review",
  done: "Done",
  canceled: "Canceled",
};

/** The optional modes an ask can run in (lattice/worker/skills.py), with the name the owner sees. */
export const SKILLS = { debug: "Debug", refactor: "Refactor", tests: "Tests", answer: "Answer", audit: "Audit" } as const;
export type SkillName = keyof typeof SKILLS;

// Linear's convention: 0 = no priority, 1 = urgent … 4 = low.
export const PRIORITIES = [0, 1, 2, 3, 4] as const;
export type Priority = (typeof PRIORITIES)[number];

export interface Project {
  id: string;
  key: string;
  name: string;
  description: string;
  color: string;
  createdAt: string;
  updatedAt: string;
}

interface Claim {
  id: string;
  agent: string;
  claimedAt: string;
  leaseExpiresAt: string;
}

export interface Issue {
  id: string;
  projectId: string;
  parentId: string | null;
  /** The id of the finished ask this issue publishes, when it is a publish part: no ask of its own. */
  publishFor?: string | null;
  number: number;
  identifier: string;
  title: string;
  description: string;
  status: Status;
  priority: Priority;
  assignee: string | null;
  estimateDays: number | null;
  startDate: string | null;
  dueDate: string | null;
  completedAt: string | null;
  createdAt: string;
  updatedAt: string;
  claim: Claim | null;
  stage: IssueStage | null;
  /** Immutable server-owned creation origin; absent on older projections. */
  origin?: "ordinary" | "publication" | null;
  /** Who filed it: the owner via the New request box, else an agent. Absent on older projections. */
  filedBy?: "owner" | "agent";
  /** When the owner paused the ask (the queue skips it and its parts until resumed); null or absent when it runs. */
  pausedAt?: string | null;
  /** Server-owned, nondecreasing discovery chain bound; absent on older projections. */
  discoveryDepth?: number;
  /** Trusted creation receipt; reused ordinary targets have no discovery badge. */
  discovery?: { sourceIssueId: string; sourceIdentifier: string; kind: "blocker" | "follow-up" };
}

export interface Dependency {
  issueId: string;
  dependsOnId: string;
}

type ReadinessState = "ready" | "blocked" | "waiting_on_children" | "claimed" | "active" | "unplanned" | "paused" | "resolved";

interface Readiness {
  state: ReadinessState;
  reasons: string[];
  /** Unresolved issues (direct or inherited from an ancestor) that block this one. */
  blockerIds: string[];
}

export interface IssueView extends Issue {
  readiness: Readiness;
}
