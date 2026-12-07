import type { ConnectionWindow } from "@/lib/api";

export const CONNECTION_WINDOWS: Record<ConnectionWindow["window"], string> = {
  five_hour: "5-hour",
  weekly: "Weekly",
};

export function formatQuotaReset(iso: string | null) {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleString([], {
    weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
}
