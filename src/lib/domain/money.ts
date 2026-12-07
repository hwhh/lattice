/** An estimate at API rates, never a bill: "≈ $0.74", or "—" when the price is unknown. */
export function approxUsd(usd: number | null | undefined): string {
  if (typeof usd !== "number" || !Number.isFinite(usd) || usd < 0) return "—";
  return `≈ $${usd.toFixed(2)}`;
}
