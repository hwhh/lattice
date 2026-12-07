const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === "object" && value !== null && !Array.isArray(value);
const str = (value: unknown) => (typeof value === "string" && value !== "" ? value : undefined);
const strings = (value: unknown): string[] => (Array.isArray(value) ? value.filter((v): v is string => typeof v === "string" && v !== "") : []);
const records = (value: unknown): Record<string, unknown>[] => (Array.isArray(value) ? value.filter(isRecord) : []);

/** What a planned ask will do, read from its plan run's ```json plan fence: the goal, Done when, Out of scope and the chunk titles. */
export interface PlanSummary {
  goal: string;
  doneWhen: string[];
  outOfScope: string[];
  chunks: { id: string; title: string }[];
}

/** Every opening of a plan fence, however written, and the one strict form the TypeScript planner wrote. */
const PLAN_OPENING = /(?:^|\n)[ \t]*(?:`{3,}|~{3,})[ \t]*json[ \t]+plan/gi;
const PLAN_FENCE = /(?:^|\n)```json plan\r?\n([\s\S]*?)\r?\n```\r?(?=\n|$)/g;

/**
 * The plan markdown's one ```json plan fence read as a summary. Null for no
 * fence, more than one, JSON that does not parse to an object, or a missing goal. A list or chunk of the wrong type is dropped on its own.
 */
export function parsePlanFence(markdown: string): PlanSummary | null {
  const fences = [...markdown.matchAll(PLAN_FENCE)];
  if (fences.length !== 1 || [...markdown.matchAll(PLAN_OPENING)].length !== 1) return null;
  let value: unknown;
  try {
    value = JSON.parse(fences[0][1]);
  } catch {
    return null;
  }
  if (!isRecord(value)) return null;
  const goal = str(value.goal);
  if (!goal) return null;
  return {
    goal,
    doneWhen: strings(value.done_when),
    outOfScope: strings(value.out_of_scope),
    chunks: records(value.chunks).flatMap((chunk) => {
      const [id, title] = [str(chunk.id), str(chunk.title)];
      return id && title ? [{ id, title }] : [];
    }),
  };
}
