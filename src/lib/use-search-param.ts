"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { useCallback } from "react";

/** Sets or clears several URL search params in one navigation, so two changes never overwrite each other. */
export function useSetSearchParams() {
  const router = useRouter();
  return useCallback(
    (updates: Record<string, string | null>) => {
      const next = new URLSearchParams(window.location.search);
      for (const [name, value] of Object.entries(updates)) {
        if (value === null) next.delete(name);
        else next.set(name, value);
      }
      const query = next.toString();
      const { pathname } = window.location;
      router.replace(query ? `${pathname}?${query}` : pathname, { scroll: false });
    },
    [router],
  );
}

/** A URL search param as state, so views and the open issue are linkable. */
export function useSearchParam(name: string): [string | null, (value: string | null) => void] {
  const searchParams = useSearchParams();
  const setParams = useSetSearchParams();
  const set = useCallback((value: string | null) => setParams({ [name]: value }), [name, setParams]);
  return [searchParams.get(name), set];
}

/** Opens an issue on its own page. */
export function useOpenIssue() {
  const router = useRouter();
  return useCallback((identifier: string) => router.push(`/issues/${encodeURIComponent(identifier)}`), [router]);
}
