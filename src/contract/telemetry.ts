import { z } from "zod";
import { stage } from "./dispatch";

/**
 * Run telemetry: a closed vocabulary with no free-text field, so a buggy dispatcher
 * cannot store prose. Spans follow OpenTelemetry: the run span is a stage claim, phases hang off it, sessions
 * and gates off phases, tool calls off sessions. Offsets are ms from the dispatcher's claim receipt.
 */

const SPAN_STATUSES = ["open", "ok", "error", "interrupted"] as const;

export const PHASES = [
  "claim",
  "usage-check",
  "prelaunch",
  "fetch",
  "worktree",
  "oracle",
  "agent",
  "gates",
  "ci-wait",
  "pr-ready",
  "merge",
  "main-ci",
  "teardown",
] as const;
const SESSIONS = ["worker", "scope", "planner", "critic", "oracle"] as const;
const GATES = ["admission", "parse", "threads", "full-ci"] as const;
const TOOLS = ["Bash", "Read", "Edit", "Write", "Grep", "Glob", "StructuredOutput", "command", "other"] as const;

/** Programs a Bash or command tool span may name; anything else is classified `other` by the dispatcher. */
const PROGRAMS = [
  "pnpm", "npm", "npx", "node", "tsx", "vitest", "tsc", "eslint", "next", "git", "gh", "rg", "grep", "find", "ls", "cat",
  "sed", "awk", "head", "tail", "wc", "jq", "diff", "python3", "make", "curl", "mkdir", "rm", "mv", "cp", "echo", "sleep",
  "agent-wait", "pr-ready", "other",
] as const;

const MAX_OFFSET_MS = 86_400_000;

const spanId = z.string().regex(/^[a-z0-9]{1,64}$/);
const offset = z.int().min(0).max(MAX_OFFSET_MS);
const count = z.int().min(0);
/** A bare code such as `teardown-failed`: never a message, a path or anything after a colon. */
const code = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,63}$/);

const common = {
  spanId,
  startMs: offset,
  endMs: offset.optional(),
  status: z.enum(SPAN_STATUSES),
};
const child = { ...common, parentId: spanId };

export const sessionAttrs = z.strictObject({
  model: z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/).optional(),
  attempt: z.int().min(1).max(2).optional(),
  family: z.enum(["claude", "codex"]).optional(),
  mode: z.enum(["fresh", "resume", "fallback"]).optional(),
  turns: count.optional(),
  apiRetries: count.optional(),
  subtype: code.optional(),
  durationApiMs: count.optional(),
  toolsDropped: count.optional(),
  commands: count.optional(),
});
export type SessionAttrs = z.infer<typeof sessionAttrs>;

export const span = z
  .discriminatedUnion("kind", [
    z.strictObject({ ...common, kind: z.literal("run"), name: stage }),
    z.strictObject({ ...child, kind: z.literal("phase"), name: z.enum(PHASES) }),
    z.strictObject({
      ...child,
      kind: z.literal("session"),
      name: z.enum(SESSIONS),
      inputTokens: count.optional(),
      outputTokens: count.optional(),
      cacheReadTokens: count.optional(),
      cacheCreationTokens: count.optional(),
      attrs: sessionAttrs.optional(),
    }),
    z.strictObject({ ...child, kind: z.literal("gate"), name: z.enum(GATES) }),
    z.strictObject({ ...child, kind: z.literal("tool"), name: z.enum(TOOLS), program: z.enum(PROGRAMS).optional() }),
  ])
  .check((ctx) => {
    const { startMs, endMs, status } = ctx.value;
    if (ctx.value.kind === "tool" && (ctx.value.name === "Bash" || ctx.value.name === "command") !== (ctx.value.program !== undefined)) {
      ctx.issues.push({ code: "custom", message: "program is required for Bash and command tools, and refused otherwise", input: ctx.value, path: ["program"] });
    }
    if (endMs !== undefined && endMs < startMs) {
      ctx.issues.push({ code: "custom", message: "endMs must not be before startMs", input: ctx.value, path: ["endMs"] });
    }
    if ((status === "open") !== (endMs === undefined)) {
      ctx.issues.push({ code: "custom", message: "an open span has no endMs and a closed span has one", input: ctx.value, path: ["endMs"] });
    }
  });
export type Span = z.infer<typeof span>;
