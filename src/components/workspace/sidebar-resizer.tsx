"use client";

import type { KeyboardEvent, PointerEvent } from "react";
import { useSidebar } from "@/components/ui/sidebar";
import { store, useStored } from "@/lib/stored";

const WIDTH = "lattice.sidebar-width";
const DEFAULT = 264;
const MIN = 200;
const MAX = 480;
const STEP = 16;

const clamp = (width: number) => Math.round(Math.min(MAX, Math.max(MIN, width)));

/** The sidebar's width in pixels: the stored one, else the default. */
export function useSidebarWidth() {
  const stored = Number(useStored(WIDTH));
  return stored ? clamp(stored) : DEFAULT;
}

/** A handle on the sidebar's right edge: drag or use the arrow keys to resize, double-click to reset. Desktop only. */
export function SidebarResizer({ width, onResizeStart }: { width: number; onResizeStart: () => void }) {
  const { state, isMobile } = useSidebar();
  if (isMobile || state === "collapsed") return null;

  const resize = (next: number) => store(WIDTH, String(clamp(next)));
  const start = (event: PointerEvent<HTMLDivElement>) => {
    // A right-click's context menu can swallow the release, which would leave the drag running.
    if (event.button !== 0) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    onResizeStart();
  };
  const move = (event: PointerEvent<HTMLDivElement>) => {
    // The sidebar sits on the left edge, so the pointer's x is the new width.
    if (event.currentTarget.hasPointerCapture(event.pointerId)) resize(event.clientX);
  };
  const keys = (event: KeyboardEvent) => {
    const step = { ArrowLeft: -STEP, ArrowRight: STEP }[event.key];
    if (!step) return;
    event.preventDefault();
    resize(width + step);
  };

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize sidebar"
      aria-valuenow={width}
      aria-valuemin={MIN}
      aria-valuemax={MAX}
      tabIndex={0}
      onPointerDown={start}
      onPointerMove={move}
      onDoubleClick={() => resize(DEFAULT)}
      onKeyDown={keys}
      style={{ left: width }}
      className="fixed inset-y-0 z-20 w-2 -translate-x-1/2 cursor-col-resize touch-none outline-none after:absolute after:inset-y-0 after:left-1/2 after:w-px after:-translate-x-1/2 after:transition-colors hover:after:w-0.5 hover:after:bg-foreground/20 focus-visible:after:bg-ring"
    />
  );
}
