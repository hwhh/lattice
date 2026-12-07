"use client";

import Link from "next/link";
import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { PageHeader } from "./page-header";

/** The reading column a plan or session page sits in. */
export const Column = ({ children }: { children: ReactNode }) => (
  <div className="mx-auto flex w-full max-w-[760px] flex-col gap-9 px-5 pt-8 pb-24 sm:px-7 sm:pt-12">{children}</div>
);

/** A calm dead end: what is missing and the way back. Never a spinner. */
export function Gone({ title, back = { label: "Back to your asks", href: "/" } }: { title: string; back?: { label: string; href: string } }) {
  return <>
    <PageHeader>Not found</PageHeader>
    <Column>
      <div className="flex flex-col gap-3">
        <h1 className="text-[28px] leading-[1.15] font-semibold tracking-[-0.025em] [overflow-wrap:anywhere]">{title}</h1>
        <Link href={back.href} className="w-fit text-[15px] font-medium underline underline-offset-4">{back.label}</Link>
      </div>
    </Column>
  </>;
}

/** Loading, or a failed load with Retry. */
export function Pending({ label, failed, retry }: { label: string; failed: boolean; retry: () => void }) {
  return <>
    <PageHeader>{label}</PageHeader>
    <Column>
      {failed ? (
        <p role="alert" className="flex flex-wrap items-center gap-3 text-[15px]">
          Couldn’t load this page.
          <Button variant="outline" onClick={retry}>Retry</Button>
        </p>
      ) : <div aria-label="Loading" className="flex flex-col gap-6"><Skeleton className="h-10 w-3/4" /><Skeleton className="h-32" /></div>}
    </Column>
  </>;
}
