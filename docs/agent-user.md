# The agent user

Every LLM agent CLI Lattice starts (build, verify, read-only roles, the provider check, the quota probes) runs as one
dedicated macOS user, `agent`, through plain `sudo -n -u agent -- /usr/bin/env -i ...`. The worker stays you, the owner.
The boundary is the operating system's user separation: `agent` cannot read your home, your logins, or the Lattice
root. The agent-guard hook is gone, and a session that can write has no provider sandbox: inside its run it may do anything
`agent` may. A read-only session still has its provider's confinement on top: Codex's read-only filesystem profile
(its `-c` overrides), Antigravity's `--sandbox` (or a seatbelt profile when it has no tools), and for Claude permission
rules in its settings (no shell, held paths denied) rather than an operating-system sandbox.

Below, `<owner>` is your login name, `<root>` is the Lattice private root, `<agentHome>` is `agent`'s home
(`/Users/agent`).

## Host steps, in order

1. Create the `agent` user: standard (not an administrator), hidden from the login window. In System Settings, Users
   and Groups, add a Standard user named `agent`; then
   `sudo dscl . -create /Users/agent IsHidden 1`.
2. Close your home to other users: `chmod 700 ~` and `chmod -N ~` (removes any ACL). The worker refuses to start if your
   home is not mode 0700 or holds an ACL entry.
3. Create `runsDir`, a new empty folder beside the Lattice root and outside your home, mode 0700. `agent` gets only
   `search` on the folder itself (it can pass through to its run, never list, create or replace one), plus a separate
   full entry that only the runs made inside it inherit. Your entry carries `writesecurity`: the folders `agent` makes
   inside a run are `agent`'s, and the cleanup and the tree walk must still change their modes:

   ```sh
   mkdir -m 700 <runs-dir>          # any path outside ~, beside <root>
   chmod +a "user:<owner> allow list,add_file,search,add_subdirectory,delete_child,readattr,writeattr,readextattr,writeextattr,readsecurity,writesecurity,file_inherit,directory_inherit" <runs-dir>
   chmod +a "user:agent allow search" <runs-dir>
   chmod +a "user:agent allow list,add_file,search,add_subdirectory,delete_child,readattr,writeattr,readextattr,writeextattr,readsecurity,only_inherit,file_inherit,directory_inherit" <runs-dir>
   ```

   Then set `runsDir` in host.json to that path.
4. Delete `<root>/bases` and `<root>/runs` (the layout from before the per-run clones).
5. Let you run commands as `agent` without a password, and keep `sudo` from allocating a terminal (the session group
   must stay the worker's group). `sudo visudo -f /etc/sudoers.d/lattice`:

   ```
   <owner> ALL=(agent) NOPASSWD: ALL
   Defaults:<owner> !use_pty
   ```

6. Log the CLIs in as `agent`, each through `sudo -u agent -i`:
   - Claude: a full login, which Claude keeps in a keychain. `agent` never logs in, so first give it one with an empty
     password (its guard is the agent's file permissions), named anything but `login`, which macOS ties to the account
     password. As you (the owner):

     ```zsh
     sudo -n -u agent /usr/bin/env -i HOME=<agentHome> PATH=/usr/bin:/bin /bin/sh -c 'set -e; k=$HOME/Library/Keychains/lattice.keychain-db; security create-keychain -p "" "$k" </dev/null; security set-keychain-settings "$k"; security list-keychains -d user -s "$k"; security default-keychain -d user -s "$k"'
     ```

     Then `sudo -u agent -i env CLAUDE_CONFIG_DIR=<claudeConfigDir> claude auth login --claudeai`: open the link it
     prints and paste the code back. The launch script unlocks the keychain before each agent CLI, since a restart locks
     it. A `claude setup-token` login cannot read usage, so its connection card shows no limits. Then run
     `provider check claude` (worker paused) to prove the login works.
   - Codex: `codex login`.
   - Antigravity: its login lands in `<agentHome>/.local/share/lattice-antigravity`. As `agent` (`sudo -u agent -i`):
     `mkdir -p -m 700 ~/.local/share/lattice-antigravity`, then
     `env HOME="$HOME/.local/share/lattice-antigravity" AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 /absolute/path/to/agy acp --login`.
7. Install the toolchain the profiles' `pathPrepend` entries need (node, uv, and so on) where `agent` can run it:
   Homebrew, not your home. A Homebrew keg path with an `@`, such as `/opt/homebrew/opt/node@24/bin`, is fine in
   `pathPrepend`; no symlink is needed.
8. Move `antigravityBin`, and any other CLI binary named in host.json, out of your home to a place `agent` can execute.
9. Set in host.json: `agentUser` (`agent`), `agentHome` (`/Users/agent`), `sudoBin` (`/usr/bin/sudo`) and
   `claudeConfigDir` (`<agentHome>/.claude`). `agentHome` must exist and must not be inside your home. It must stay traversable by you
   (the default mode 0750, group staff; do not make it 0700): the worker checks `<agentHome>/.claude`.
10. Deploy this change together with the per-run clones change (`runsDir`), then restart the worker.
11. Do one real run, then check:
    - `ps -o user= -p <session pid>` prints `agent`.
    - `sudo -u agent ls ~<owner>` is refused with "Permission denied".

The worker checks the first two at start and refuses (exit 2, before any session) when your home is open or has an ACL,
when `agentUser` does not exist, is you, or is root.

## What this accepts

These are known and accepted, in plain words:

- Agents can read each other's run folders: runsDir's inherited entry gives `agent` access to all of them, and every
  session is the same user. They cannot list runsDir or replace a run folder in it, so the path of a run is the owner's.
- Inside a run an agent can plant links where the owner writes or reads next. Every owner write and read below a run
  goes through descriptors and refuses a link (`lattice/runner/inrun.py`).
- A process an agent detaches (`setsid`) leaves the run's process group and can outlive its run. Killing a session
  kills the group, not such a process.
- The model logins live in `agent`'s home, and with an open network a hostile agent can send them out. They are
  model logins only; no GitHub or Lattice credential is ever in an agent's environment.
- The launch is plain `sudo -u`, not `launchctl asuser`, so your GUI login session's bootstrap namespace stays
  reachable to `agent`: things served there, such as the clipboard, may be readable.
- Folders nested in one an agent cloned whole (`clonefile`, as `uv` installs packages) do not inherit your entry. Where you are
  refused, the worker has `agent` add the entry to its own folders and tries again. A hostile agent can still lock a file
  (`chflags uchg`): the sweep keeps that run and reports it; remove it by hand.
