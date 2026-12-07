import { Suspense } from "react";
import { NewAsk } from "@/components/ask/new-ask";

export default function Home() {
  return <Suspense><NewAsk /></Suspense>;
}
