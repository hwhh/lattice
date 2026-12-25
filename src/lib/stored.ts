"use client";

import { useSyncExternalStore } from "react";

// Storage can be blocked (private windows, site settings): values then live in memory for this tab.
const memory = new Map<string, string>();
const listeners = new Set<() => void>();
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => void listeners.delete(listener);
};

// Memory holds only values whose write failed, so storage (and other tabs' writes) is read otherwise.
export function readStored(key: string) {
  if (memory.has(key)) return memory.get(key)!;
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

/** A per-browser setting; null on the server, while hydrating, and until one is stored. */
export function useStored(key: string): string | null {
  return useSyncExternalStore(subscribe, () => readStored(key), () => null);
}

/** An empty value removes the key. */
export function store(key: string, value: string) {
  try {
    if (value) window.localStorage.setItem(key, value);
    else window.localStorage.removeItem(key);
    memory.delete(key);
  } catch {
    memory.set(key, value);
  }
  for (const listener of listeners) listener();
}

/** Removes every key that starts with `prefix`, but those in `kept`. */
export function unstore(prefix: string, kept: ReadonlySet<string>) {
  let keys = [...memory.keys()];
  try {
    keys = [...keys, ...Object.keys(window.localStorage)];
  } catch {
    // Blocked storage holds nothing to remove.
  }
  for (const key of keys) if (key.startsWith(prefix) && !kept.has(key)) store(key, "");
}

/** Where the words the owner has typed for an ask, and not yet sent, are kept. */
export const draftKey = (ref: string) => `lattice.draft.${ref}`;
