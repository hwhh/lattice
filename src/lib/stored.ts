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

export function store(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    memory.set(key, value);
  }
  for (const listener of listeners) listener();
}
