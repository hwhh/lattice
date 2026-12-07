/** A run of text, set as code when it sat between backticks and bold between `**`. Rendered as a text node, so markup in it stays literal. */
export interface TextSpan {
  text: string;
  code: boolean;
  bold?: true;
}

const CODE = /`([^`\n]+)`/g;
const BOLD = /\*\*([^*\n]+)\*\*/g;

/** `**bold**` spans of text outside code; a lone or empty pair of asterisks is plain text. */
function boldSpans(text: string): TextSpan[] {
  const spans: TextSpan[] = [];
  let at = 0;
  for (const match of text.matchAll(BOLD)) {
    if (match.index > at) spans.push({ text: text.slice(at, match.index), code: false });
    spans.push({ text: match[1], code: false, bold: true });
    at = match.index + match[0].length;
  }
  if (at < text.length) spans.push({ text: text.slice(at), code: false });
  return spans;
}

/** `code` and `**bold**` spans; a lone backtick is plain text, and asterisks inside code stay literal. */
export function textSpans(text: string): TextSpan[] {
  const spans: TextSpan[] = [];
  let at = 0;
  for (const match of text.matchAll(CODE)) {
    if (match.index > at) spans.push(...boldSpans(text.slice(at, match.index)));
    spans.push({ text: match[1], code: true });
    at = match.index + match[0].length;
  }
  if (at < text.length) spans.push(...boldSpans(text.slice(at)));
  return spans;
}
