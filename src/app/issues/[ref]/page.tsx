import { Suspense } from "react";
import { IssueRoute } from "./issue-route";

// The export has one page, issues/_.html, which the API serves for every reference.
export function generateStaticParams() {
  return [{ ref: "_" }];
}

export default function IssuePageRoute() {
  return (
    <Suspense>
      <IssueRoute />
    </Suspense>
  );
}
