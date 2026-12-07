"use client";

import { useState, type FormEvent } from "react";
import { Fault, Section } from "@/components/settings/section";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { inlineError, useAddMember, useGithubUser, useMembers, useRemoveMember, useSession, type Member } from "@/lib/api";

export function PeopleSection() {
  const session = useSession(true);
  if (session.data?.role !== "owner") {
    return (
      <Section title="People">
        <p className="text-sm text-muted-foreground">{session.data ? "Only the owner manages people." : session.isError ? "Couldn’t load your account." : "Loading…"}</p>
      </Section>
    );
  }
  return <Members />;
}

function Members() {
  const members = useMembers(true);
  const add = useAddMember();
  const remove = useRemoveMember();
  const [login, setLogin] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    add.mutate(login, { onSuccess: () => setLogin("") });
  };
  return (
    <Section title="People" hint="Only people on this list can sign in.">
      <form onSubmit={submit} className="flex flex-wrap gap-2">
        <Label htmlFor="member-login" className="sr-only">GitHub username</Label>
        <Input id="member-login" className="h-11 flex-1 basis-56 rounded-xl px-3.5" placeholder="GitHub username" value={login} onChange={(e) => setLogin(e.target.value)} autoComplete="off" />
        <Button type="submit" className="h-11 px-5" disabled={add.isPending || !login.trim()}>Add</Button>
      </form>
      <Fault message={inlineError(add.error)} />
      <Fault message={inlineError(remove.error)} />
      {members.isError ? (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn’t load people. <Button variant="outline" size="sm" onClick={() => members.refetch()}>Retry</Button>
        </p>
      ) : !members.data ? <p role="status" className="text-sm text-muted-foreground">Loading people…</p> : (
        <ul className="flex flex-col">
          {members.data.map((member) => (
            <Person key={member.id} member={member} removing={remove.isPending} onRemove={() => remove.mutate(member.github_id)} />
          ))}
        </ul>
      )}
    </Section>
  );
}

/** A removed member stays listed: the API cannot admit the same GitHub account again, so the row says why. */
function Person({ member, removing, onRemove }: { member: Member; removing: boolean; onRemove: () => void }) {
  const user = useGithubUser(member.github_id);
  const name = user.data?.login ?? `GitHub #${member.github_id}`;
  return (
    <li className="flex items-center gap-3.5 border-b py-3.5">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      {user.data ? <img src={user.data.avatar_url} alt="" className="size-8 shrink-0 rounded-full bg-muted" /> : <span aria-hidden className="size-8 shrink-0 rounded-full bg-muted" />}
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="truncate text-sm">{name}</span>
        {!member.enabled && <span className="text-[13px] text-muted-foreground">Removed</span>}
      </div>
      {member.enabled && <Button variant="ghost" className="h-10 px-3 text-destructive" disabled={removing} aria-label={`Remove ${name}`} onClick={onRemove}>Remove</Button>}
    </li>
  );
}
