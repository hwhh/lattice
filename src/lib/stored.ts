"use client";

import { useState, useSyncExternalStore } from "react";
import { z } from "zod";
import { useHydrated } from "@/lib/api";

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

/** Where the words the owner has typed and not yet sent are kept: `id` is the issue's or the park's claim, never a reference that a reopened folder gives out again. */
export const draftKey = (id: string) => `lattice.draft.${id}`;

/**
 * What a box holds: read from storage once, when it opens after hydration, then its own, with every change written through. Storage is not read
 * again while it is open, so another tab's box never changes this one.
 */
export function useDraft(key: string) {
  const hydrated = useHydrated();
  const [held, setHeld] = useState<{ key: string; value: string } | null>(null);
  if (hydrated && held?.key !== key) setHeld({ key, value: readStored(key) ?? "" });
  const value = held?.key === key ? held.value : "";
  return {
    value,
    /** `stored` false: the box holds it, but it is not worth opening with again. */
    keep(next: string, stored = true) {
      setHeld({ key, value: next });
      store(key, stored ? next : "");
    },
    /** Takes the draft out of storage as it is sent, so that no box opens on it meanwhile; the box still holds it until `sent`. */
    send() {
      if (readStored(key) === value) store(key, "");
      return {
        sent: () => setHeld({ key, value: "" }),
        /** Puts it back, also after the box closed, unless something newer is stored. */
        failed: () => { if (readStored(key) === null) store(key, value); },
      };
    },
  };
}

/** A draft of several fields, kept as one. A stored value of any other shape reads as nothing. */
export function useDraftFields<Shape extends z.ZodRawShape>(key: string, shape: z.ZodObject<Shape>, worthKeeping: (fields: Partial<z.infer<z.ZodObject<Shape>>>) => boolean = () => true) {
  const draft = useDraft(key);
  let fields: Partial<z.infer<z.ZodObject<Shape>>> = {};
  try {
    fields = (shape.partial().safeParse(JSON.parse(draft.value)).data ?? {}) as typeof fields;
  } catch {
    // Nothing kept, or not JSON.
  }
  const keep = (change: typeof fields) => {
    const next = { ...fields, ...change };
    draft.keep(JSON.stringify(next), worthKeeping(next));
  };
  return { fields, keep, send: draft.send };
}
