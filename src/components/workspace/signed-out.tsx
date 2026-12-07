import { Button } from "@/components/ui/button";

/** Shown after sign-out in place of the workspace. A plain link, not a router one: /auth/login is the API's route, not a page in the export. */
export function SignedOut() {
  return (
    <main className="flex min-h-screen flex-col items-center justify-center gap-6 p-6 text-center">
      <h1 className="text-2xl font-semibold">You’re signed out</h1>
      <Button asChild className="h-11 px-5"><a href="/auth/login">Sign in</a></Button>
    </main>
  );
}
