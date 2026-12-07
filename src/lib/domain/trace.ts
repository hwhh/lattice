import type { RunHistoryEntry, Stage } from "@/contract/dispatch";
import type { SessionAttrs, Span } from "@/contract/telemetry";

/** The waits, spans and decisions of an issue trace as `GET /api/issues/:ref/trace` returns them, and helpers that display them. */

type WaitClass = "queued" | "usage-hold" | "paused" | "parked" | "blocked" | "unknown";

export interface Tokens {
  input: number;
  output: number;
  cacheRead: number;
  cacheCreation: number;
}

export interface Wait {
  class: WaitClass;
  start: string;
  end: string;
  ms: number;
  nextStage: Stage | null;
}

interface SessionTime {
  byTool: { label: string; ms: number; count: number }[];
  /** Null when the session was not fully measured: Codex, dropped tool spans, or never closed. */
  thinkingMs: number | null;
  /** The tool that took over half the session. */
  anomaly: string | null;
}

export interface SpanNode {
  id: string;
  kind: Span["kind"];
  name: string;
  program: string | null;
  startMs: number;
  endMs: number | null;
  status: Span["status"];
  /** The span was cut to fit inside its run. */
  clamped: boolean;
  tokens?: Tokens | null;
  attrs?: SessionAttrs;
  time?: SessionTime;
  children: SpanNode[];
}

export interface AnsweredDecision {
  stage: RunHistoryEntry["stage"];
  answeredAt: string;
  /** Who gave the answers now on record: an owner override of the oracle reads owner, with `overridden` true. */
  answeredBy: "owner" | "oracle";
  overridden: boolean;
  items: { q: string; answer: string }[];
}
