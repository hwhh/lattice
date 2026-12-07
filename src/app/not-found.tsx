import Link from "next/link";
import { PageHeader } from "@/components/layout/page-header";

export default function NotFound() {
  return (
    <>
      <PageHeader>Not found</PageHeader>
      <div className="mx-auto flex w-full max-w-[720px] flex-col gap-3 px-5 pt-16 sm:px-8">
        <h1 className="text-[28px] leading-[1.15] font-semibold tracking-[-0.025em] sm:text-[34px]">This page could not be found</h1>
        <p className="text-[17px] text-muted-foreground">The link may be old, or the page has moved.</p>
        <Link href="/" className="mt-3 w-fit text-[15px] font-medium underline underline-offset-4">Go home</Link>
      </div>
    </>
  );
}
