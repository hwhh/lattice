"use client";

import Link from "next/link";
import type { ReactNode } from "react";
import { SidebarTrigger } from "@/components/ui/sidebar";
import { ControlMenu } from "@/components/workspace/control-menu";

/** A trail of links that ends at the current page. */
export function Crumbs({ trail, current }: { trail: { label: string; href: string }[]; current: string }) {
  return (
    <nav aria-label="Breadcrumb" className="flex min-w-0 flex-wrap items-baseline gap-x-1.5 gap-y-0.5">
      {trail.map((crumb) => <span key={crumb.href} className="inline-flex min-w-0 items-baseline gap-1.5">
        <Link className="max-w-48 truncate hover:underline" href={crumb.href}>{crumb.label}</Link><span aria-hidden>/</span>
      </span>)}
      <span aria-current="page" className="max-w-48 truncate font-medium text-foreground">{current}</span>
    </nav>
  );
}

export function PageHeader({ children, actions }: { children: ReactNode; actions?: ReactNode }) {
  return (
    <header className="workspace-topbar flex min-h-[45px] shrink-0 items-center gap-2 border-b px-3 py-1.5 sm:px-[17px]">
      <SidebarTrigger aria-label="Toggle ask sidebar" className="shrink-0" />
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">{children}</div>
      <div className="flex shrink-0 items-center gap-2">
        <ControlMenu />
        {actions}
      </div>
    </header>
  );
}
