"use client";

import { useRef } from "react";

/** Runs a write at most once at a time. `disabled={isPending}` only applies after a re-render, so a fast double-click would otherwise send twice. */
export function useSingleFlight() {
  const busy = useRef(false);
  return (start: (done: () => void) => void) => {
    if (busy.current) return;
    busy.current = true;
    start(() => {
      busy.current = false;
    });
  };
}
