import type { Metadata } from "next";
import { Suspense } from "react";
import { SessionRoute } from "./session-route";

export const metadata: Metadata = { title: "Agent session | Lattice" };

export default function SessionPage() {
  return <Suspense><SessionRoute /></Suspense>;
}
