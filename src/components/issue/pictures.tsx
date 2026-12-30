"use client";

import { X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { MAX_ATTACHMENTS } from "@/contract/attachments";
import { ApiError, attachmentUrl, inlineError, useAddAttachment, useAttachments, useDeleteAttachment } from "@/lib/api";
import { PICTURE_ACCEPT, pictureUpload, takePictures } from "@/lib/picture";
import { useSingleFlight } from "@/lib/use-single-flight";
import { cn } from "@/lib/utils";

/**
 * An ask's pictures under its message, each opening full size in a new tab, and the control that adds more. Agents
 * read an ask's pictures when they next claim it, so one added later reaches the next stage, not a run in flight.
 * `editable` is false for a part the plan wrote: it carries no pictures of its own.
 */
export function Pictures({ issueRef, editable, className }: { issueRef: string; editable: boolean; className?: string }) {
  const pictures = useAttachments(issueRef).data ?? [];
  const add = useAddAttachment();
  const remove = useDeleteAttachment();
  const once = useSingleFlight();
  const input = useRef<HTMLInputElement>(null);
  // A file left out, or a picture the browser cannot read, never reaches the server, so its message is kept here.
  const [notice, setNotice] = useState<string | null>(null);
  const error = [notice, inlineError(add.error)].filter(Boolean).join(" ");
  const full = pictures.length >= MAX_ATTACHMENTS;

  const attach = (files: File[]) =>
    once(async (done) => {
      const { taken, left } = takePictures(files, MAX_ATTACHMENTS - pictures.length);
      setNotice(left);
      add.reset();
      try {
        for (const file of taken) await add.mutateAsync({ ref: issueRef, picture: await pictureUpload(file) });
      } catch (failure) {
        // A refused upload is already on the mutation; anything else came from reading the file.
        if (!(failure instanceof ApiError) && failure instanceof Error) setNotice([left, failure.message].filter(Boolean).join(" "));
      } finally {
        done();
      }
    });

  if (pictures.length === 0 && !editable) return null;
  return (
    <div className={cn("flex min-w-0 flex-col gap-1.5", className)}>
      {pictures.length > 0 && (
        <ul aria-label="Pictures" className="flex flex-wrap justify-[inherit] gap-2">
          {pictures.map((picture) => (
            <li key={picture.id} className="group/picture relative">
              <Picture id={picture.id} name={picture.name} />
              {editable && (
                <button
                  type="button"
                  aria-label={`Remove ${picture.name}`}
                  disabled={remove.isPending}
                  onClick={() => remove.mutate(picture.id)}
                  className="absolute -top-1.5 -right-1.5 flex size-5 items-center justify-center rounded-full border bg-background text-muted-foreground opacity-0 shadow-xs outline-none group-hover/picture:opacity-100 hover:text-foreground focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <X className="size-3" />
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {editable && (
        <>
          <input
            ref={input}
            type="file"
            accept={PICTURE_ACCEPT}
            multiple
            hidden
            onChange={(e) => {
              attach([...(e.target.files ?? [])]);
              e.target.value = "";
            }}
          />
          <button
            type="button"
            disabled={full || add.isPending}
            title={full ? `At most ${MAX_ATTACHMENTS} pictures` : undefined}
            onClick={() => input.current?.click()}
            className="self-end rounded-sm text-xs text-muted-foreground outline-none hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-50"
          >
            {add.isPending ? "Attaching…" : "Attach picture"}
          </button>
        </>
      )}
      {error && (
        <p role="alert" className="text-xs text-destructive [overflow-wrap:anywhere]">
          {error}
        </p>
      )}
    </div>
  );
}

function Picture({ id, name }: { id: string; name: string }) {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    const controller = new AbortController();
    let source: string | undefined;
    attachmentUrl(id, controller.signal).then(
      (value) => {
        if (controller.signal.aborted) URL.revokeObjectURL(value);
        else setUrl(source = value);
      },
      () => { if (!controller.signal.aborted) setUrl(""); },
    );
    return () => {
      controller.abort();
      if (source) URL.revokeObjectURL(source);
    };
  }, [id]);
  if (!url) return <span>{url === "" ? `Couldn’t load ${name}` : name}</span>;
  return (
    <a href={url} target="_blank" rel="noreferrer" className="block rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={url} alt={name} loading="lazy" className="max-h-32 max-w-full rounded-lg border object-contain" />
    </a>
  );
}
