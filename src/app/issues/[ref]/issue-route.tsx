"use client";

import { usePathname } from "next/navigation";
import { AskPage } from "@/components/ask/ask-page";
import { useHydrated } from "@/lib/api";

/** The reference comes from the address bar: the export's params are always "_". */
export function IssueRoute() {
  const ref = usePathname().split("/")[2];
  const hydrated = useHydrated();
  return hydrated ? <AskPage issueRef={ref} /> : null;
}
