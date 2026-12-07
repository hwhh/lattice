# Security policy

Report vulnerabilities privately. On this repository's Security tab, choose
"Report a vulnerability" (GitHub private vulnerability reporting). Please do not
open a public issue or pull request for a security problem.

Lattice runs coding agents with broad local permissions, so these are in scope:

- agent escape: an agent acting outside its worktree or sandbox
- credential exposure: tokens, keys or other secrets leaking into logs, commits,
  PRs or agent output
- prompt injection through GitHub content (issues, PR text, comments) that
  steers an agent into unintended actions

Include what you saw, the steps to reproduce it, and the version or commit. We
will acknowledge your report and keep you updated until it is fixed.
