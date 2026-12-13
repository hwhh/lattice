import type { WorkLeaf } from "@/lib/api-types";

const STATE_WORDS: Record<WorkLeaf["state"], string> = {
  running: "Working",
  queued: "Queued",
  "needs-you": "Needs you",
  blocked: "Blocked",
  paused: "Paused",
  done: "Shipped",
};

/** The one word for a leaf's state. A state this build does not know reads as Blocked: not moving, and not claimed to be fine. */
const stateWord = (state: string): string => (Object.hasOwn(STATE_WORDS, state) ? STATE_WORDS[state as WorkLeaf["state"]] : "Blocked");

/** Stage and state as one phrase: "Build · Queued". Shipped and stage-less work is just its state. A held claim with the controller silent reads "Claimed", never "Working". */
export function whereWord({ stage, state }: Pick<WorkLeaf, "stage" | "state">, live: boolean): string {
  const word = state === "running" && !live ? "Claimed" : stateWord(state);
  if (state === "done" || !stage || stage === "close") return word;
  return `${stage.charAt(0).toUpperCase()}${stage.slice(1)} · ${word}`;
}

/** What a stage is doing while its claim runs. */
const WORKING = { plan: "planning", answer: "answering", build: "building", verify: "checking", merge: "merging" } as const;

export const working = (stage: string | null): string => (stage && Object.hasOwn(WORKING, stage) ? WORKING[stage as keyof typeof WORKING] : "working");
