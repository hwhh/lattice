/** A list in a playback: its items, and the `(and N more)` line that stands for a dropped tail, shown as written. */
export interface PlaybackList {
  items: string[];
  more: string | null;
}

/** A scope playback read as its sections. Every field is the text as written, a cut field's `…` included. */
export interface Playback {
  lead: string;
  goal: string;
  doneWhen: PlaybackList;
  inScope: string;
  outOfScope: PlaybackList;
  constraints: string;
}

const LEAD = "Here is what I think you want.";
const MORE = /^\(and [1-9]\d* more\)$/;

function list(lines: string[]): PlaybackList | null {
  const last = lines.at(-1);
  const more = last !== undefined && MORE.test(last) ? last : null;
  const items = more ? lines.slice(0, -1) : lines;
  return items.every((line) => line.startsWith("- ")) ? { items: items.map((line) => line.slice(2)), more } : null;
}

/**
 * The sections of a scope playback as the TypeScript dispatcher wrote it: the lead line, `Goal:`, `Done when:` and its list,
 * `In scope:`, `Out of scope:` and its list, then `Constraints held:`. Null for any text not laid out exactly so,
 * which then renders as plain text.
 */
export function parsePlayback(text: string): Playback | null {
  const lines = text.split("\n");
  if (lines[0] !== LEAD || !lines[1]?.startsWith("Goal: ") || lines[2] !== "Done when:") return null;
  const out = lines.indexOf("Out of scope:", 3);
  const last = lines.length - 1;
  if (out < 4 || !lines[out - 1].startsWith("In scope: ") || last <= out || !lines[last].startsWith("Constraints held: ")) return null;
  const doneWhen = list(lines.slice(3, out - 1));
  const outOfScope = list(lines.slice(out + 1, last));
  if (!doneWhen || !outOfScope) return null;
  return { lead: LEAD, goal: lines[1].slice(6), doneWhen, inScope: lines[out - 1].slice(10), outOfScope, constraints: lines[last] };
}

/** A mismatch playback, as the TypeScript dispatcher wrote it: the oracle's finding on the first line, then a playback. Null for anything else. */
export function parseMismatch(text: string): { finding: string; playback: Playback } | null {
  const at = text.indexOf("\n");
  const playback = at > 0 ? parsePlayback(text.slice(at + 1)) : null;
  return playback ? { finding: text.slice(0, at), playback } : null;
}
