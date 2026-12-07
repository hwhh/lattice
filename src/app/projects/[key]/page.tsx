import { Suspense } from "react";
import { ProjectRoute } from "./project-route";

// The export has one page, projects/_.html, which the API serves for every project key.
export function generateStaticParams() {
  return [{ key: "_" }];
}

export default function ProjectPageRoute() {
  return (
    <Suspense>
      <ProjectRoute />
    </Suspense>
  );
}
