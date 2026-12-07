# Isolation and cleanup

Headless: use the supplied worktree; create/remove nothing.

A hook, permission or sandbox denial is a red flag: stop and report the exact denial. Never retry the same effect through another tool (Bash, an interpreter, a copy).

## Create (interactive)
One chunk/worktree from fetched origin, never a stale local default.
```bash
git fetch --prune origin
git rev-parse --verify origin/<default>   # unresolved: no remote or default; stop and ask, there is no local-merge path
PRIMARY="$(git worktree list --porcelain | sed -n '1s/^worktree //p')"   # first entry is the primary, even from a linked worktree
EXCLUDE="$(git -C "$PRIMARY" rev-parse --path-format=absolute --git-common-dir)/info/exclude"
git -C "$PRIMARY" check-ignore -q .worktrees/<id> || { mkdir -p "${EXCLUDE%/*}" && printf '\n.worktrees/\n' >> "$EXCLUDE"; }
git worktree add -b chunk/<id> "$PRIMARY/.worktrees/<id>" origin/<default>
cd "$PRIMARY/.worktrees/<id>" && agent-gc register-worktree --purge-ignored "$PWD"   # fresh, disposable checkouts only
```
- Never nest worktrees, stash or reset the primary.
- Verify: `git worktree add --detach "$PRIMARY/.worktrees/<id>-verify" <sha>`; verifier scratch stays outside.
- Fresh checkouts copy only tracked files: copy missing local config without printing, install dependencies fresh, initialise submodules.
- Yarn `nmMode: hardlinks-global`: never mutate linked `node_modules` (including patch-package/generated postinstalls): writes reach the shared store. Use `patch:` or `nmMode: classic`. `YN0074` means fallback, not verified hardlinks.
- Persist evidence outside the worktree for **pr**: `printf '%s\n' "$ISO_EVIDENCE" > "$(git rev-parse --git-dir)/ai-skills-evidence-path"`.

## Clean up
- Runtime after PR evidence: `iso_down`; `docker rm -f <name>`; `docker volume rm <name>`. Keep shared stacks. Name owned targets at creation; remove exactly those. No prune, pkill -f, glob or computed-path rm -rf. Check `docker ps`/`git worktree list` for owned leftovers.
- Verify immediately on return: run this check/remove together. Any other outcome is a red flag; retain the tree as evidence.
```bash
st="$(git -C "$CHUNK_WT" status --porcelain; git -C "$VERIFY_WT" status --porcelain)"; head="$(git -C "$CHUNK_WT" rev-parse HEAD)"
echo "status:[$st] head:$head pushed:$PUSHED_SHA"
[ -z "$st" ] && [ "$head" = "$PUSHED_SHA" ] && git worktree remove "$VERIFY_WT"
```
- Keep chunk tree/branch for review fixes until merge, then:
```bash
git -C "$PRIMARY" switch <default> && git -C "$PRIMARY" pull --ff-only origin <default>
git -C "$PRIMARY" fetch --prune origin
git -C <worktree> status --short; git -C <worktree> clean -ndx   # no source changes; inspect ignored targets
gh pr view <PR> --json state,headRefOid     # must read MERGED at exactly `git rev-parse chunk/<id>`
git worktree remove <worktree> && git worktree prune
git branch -D chunk/<id>; git push origin --delete chunk/<id>   # the push only if the merge left the branch
agent-gc forget-worktree <worktree>
```
- Squash lacks ancestry: `branch -d` refuses. `-D` requires the exact-head MERGED check above. If `--ff-only` fails, inspect divergent local commits; never merge over them.
- Crash backstop: agent-gc removes clean merged-or-closed trees after 10 inactive days. On resume: `agent-gc touch-worktree "$PWD"`.
