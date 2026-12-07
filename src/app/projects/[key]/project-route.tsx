"use client";

import { usePathname } from "next/navigation";
import { NewAsk } from "@/components/ask/new-ask";
import { useHydrated } from "@/lib/api";
import { decodeKey } from "@/lib/domain/work-view";

/** The project key comes from the address bar: the export's params are always "_". */
export function ProjectRoute() {
  const segment = usePathname().split("/")[2];
  const key = segment ? decodeKey(segment) ?? "" : "";
  return useHydrated() && key ? <NewAsk projectKey={key} /> : null;
}
