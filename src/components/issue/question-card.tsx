"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { Markdown } from "@/components/ai-elements/markdown";
import { Button } from "@/components/ui/button";
import { textSpans, type TextSpan } from "@/lib/domain/plain-text";
import { parseMismatch, parsePlayback, type Playback, type PlaybackList } from "@/lib/domain/playback";
import { cn } from "cn";

/** Text with its `code` and `**bold**` spans set as such; every character is a text node, so markup stays literal. */
export function Spans({ spans }: { spans: TextSpan[] }) {
  return spans.map((span, index) =>
    span.code ? (
      <code key={index} className="rounded bg-muted px-1 font-mono text-[0.85em]">
        {span.text}
      </code>
    ) : span.bold ? (
      <strong key={index} className="font-semibold">
        {span.text}
      </strong>
    ) : (
      <span key={index}>{span.text}</span>
    ),
  );
}

const Inline = ({ text }: { text: string }) => <Spans spans={textSpans(text)} />;

/**
 * A question's text: a scope playback as its sections; a mismatch playback as the oracle's finding, then the playback's
 * sections; any other text clamped to 8 lines with "Read it all" when it runs longer.
 */
export function QuestionText({ text }: { text: string }) {
  const playback = parsePlayback(text);
  if (playback) return <PlaybackSections playback={playback} />;
  const mismatch = parseMismatch(text);
  if (!mismatch) return <ClampedText text={text} />;
  return (
    <div className="flex flex-col gap-3">
      <p className="text-[0.9rem] leading-relaxed font-medium [overflow-wrap:anywhere]">
        <Inline text={mismatch.finding} />
      </p>
      <PlaybackSections playback={mismatch.playback} />
    </div>
  );
}

function PlaybackSection({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-1">
      <h4 className="text-xs font-semibold text-muted-foreground">{title}</h4>
      {children}
    </section>
  );
}

/** A playback list; the `(and N more)` tail stays as written, after the items. */
function PlaybackItems({ list }: { list: PlaybackList }) {
  return (
    <>
      {list.items.length > 0 && (
        <ul className="flex list-disc flex-col gap-0.5 pl-5">
          {list.items.map((item, index) => (
            <li key={index}>
              <Inline text={item} />
            </li>
          ))}
        </ul>
      )}
      {list.more && <p className="text-muted-foreground">{list.more}</p>}
    </>
  );
}

/** The scope a multi-PR plan asks the owner to confirm: Goal, Done when, In scope and Out of scope, the constraints muted. */
function PlaybackSections({ playback }: { playback: Playback }) {
  return (
    <div className="flex flex-col gap-3 text-[0.9rem] leading-relaxed [overflow-wrap:anywhere]">
      <p>{playback.lead}</p>
      <PlaybackSection title="Goal">
        <p>
          <Inline text={playback.goal} />
        </p>
      </PlaybackSection>
      <PlaybackSection title="Done when">
        <PlaybackItems list={playback.doneWhen} />
      </PlaybackSection>
      <PlaybackSection title="In scope">
        <p>
          <Inline text={playback.inScope} />
        </p>
      </PlaybackSection>
      <PlaybackSection title="Out of scope">
        <PlaybackItems list={playback.outOfScope} />
      </PlaybackSection>
      <p className="text-xs text-muted-foreground">{playback.constraints}</p>
    </div>
  );
}

/** Markdown question text, clamped when tall with "Read it all" to expand. */
function ClampedText({ text }: { text: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [clipped, setClipped] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el || open) return;
    const measure = () => setClipped(el.scrollHeight > el.clientHeight + 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [text, open]);
  return (
    <div className="flex w-full min-w-0 flex-col items-start gap-1">
      <div ref={ref} data-question-body="" className={cn("w-full min-w-0 text-[0.9rem] leading-relaxed", !open && "max-h-56 overflow-hidden")}>
        <Markdown className="text-[length:inherit] leading-[inherit]">{text}</Markdown>
      </div>
      {(clipped || open) && (
        <Button type="button" variant="link" size="xs" className="px-0" onClick={() => setOpen(!open)}>
          {open ? "Show less" : "Read it all"}
        </Button>
      )}
    </div>
  );
}
