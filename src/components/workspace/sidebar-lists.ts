"use client";

import { useMemo, useState, type DragEvent } from "react";
import { readStored, store, useStored } from "@/lib/stored";

/** An ask remembered in this browser; the title is what shows until the live work view knows it. */
export type Saved = { identifier: string; title: string };

const PINNED = "lattice.pinned";

const same = (a: string, b: string) => a.toUpperCase() === b.toUpperCase();

/** Anything that is not a JSON array of the wanted shape reads as empty: stored values can be corrupt or from another version. */
function parse<T>(raw: string | null, valid: (item: unknown) => item is T): T[] {
  if (!raw) return [];
  try {
    const value: unknown = JSON.parse(raw);
    return Array.isArray(value) && value.every(valid) ? value : [];
  } catch {
    return [];
  }
}

const isText = (item: unknown): item is string => typeof item === "string";
const isSaved = (item: unknown): item is Saved =>
  typeof item === "object" && item !== null && "identifier" in item && isText(item.identifier) && "title" in item && isText(item.title);

const useList = <T,>(key: string, valid: (item: unknown) => item is T) => {
  const raw = useStored(key);
  return useMemo(() => parse(raw, valid), [raw, valid]);
};
const list = <T,>(key: string, valid: (item: unknown) => item is T) => parse(readStored(key), valid);
const save = (key: string, items: unknown[]) => store(key, JSON.stringify(items));

export const usePinned = () => useList(PINNED, isSaved);

/** Only the identifier and title are kept: callers may pass a whole row. */
const slim = ({ identifier, title }: Saved): Saved => ({ identifier, title });

export function togglePin(ask: Saved) {
  const pinned = list(PINNED, isSaved);
  save(PINNED, pinned.some((item) => same(item.identifier, ask.identifier))
    ? pinned.filter((item) => !same(item.identifier, ask.identifier))
    : [...pinned, slim(ask)]);
}

const drop = (key: string, identifier: string) => save(key, list(key, isSaved).filter((item) => !same(item.identifier, identifier)));

/** Drops a deleted ask from the pins. */
export const forget = (identifier: string) => drop(PINNED, identifier);


/** `from` takes the place of `to`. */
export function move(ids: string[], from: string, to: string): string[] {
  const next = ids.filter((id) => id !== from);
  next.splice(ids.indexOf(to), 0, from);
  return next;
}

export const savePinnedOrder = (ids: string[]) => {
  const pinned = list(PINNED, isSaved);
  save(PINNED, ids.flatMap((id) => pinned.filter((item) => item.identifier === id)));
};

/**
 * Native drag and drop within one list: props for each row by id. Dropping A on B calls `onMove(A, B)`.
 * The dragged id travels in `dataTransfer` under a type named for the list, so it is there however React has rendered
 * and a drag from another list (another type) is ignored. React state only marks the row being hovered.
 */
export function useDragReorder(list: string, onMove: (from: string, to: string) => void) {
  const type = `application/x-lattice-${list}`;
  const [over, setOver] = useState<string | null>(null);
  return (id: string) => ({
    draggable: true,
    "data-drop": over === id ? "" : undefined,
    onDragStart: (event: DragEvent) => {
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData(type, id);
    },
    onDragOver: (event: DragEvent) => {
      if (!event.dataTransfer.types.includes(type)) return;
      event.preventDefault();
      setOver(id);
    },
    onDragLeave: () => setOver((current) => (current === id ? null : current)),
    onDrop: (event: DragEvent) => {
      const from = event.dataTransfer.getData(type);
      if (!from) return;
      event.preventDefault();
      setOver(null);
      if (from !== id) onMove(from, id);
    },
    onDragEnd: () => setOver(null),
  });
}
