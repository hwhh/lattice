## Tests playbook

This task is adding tests for behaviour that exists. The branch, commits, PR, evidence and result format stay as the build
skill sets them. This playbook only governs which tests you write.

1. **Prefer extending an existing proof.** Find the proof that already sets up the scenario and add the assertion there.
   A new file or test is for a behaviour nothing exercises yet.
2. **Each test must earn its place.** It names one behaviour and fails when that behaviour breaks. Show it: break the
   behaviour (or run the test against the code without it) and record the failing line and why it fails, then restore.
   A test that passes either way is removed.
3. **Through the real entry point.** Drive the command, request or interface the user of the code would use. Fake only
   process boundaries (the stand-ins the repository already has). Never mock the project's own modules.
4. **Include a bad input.** The malformed, empty, unauthorised or repeated case the behaviour must refuse or survive,
   with its expected failure, not only the happy path.
5. **Do not pin wording or implementation.** Assert outcomes, state and exits, not message text, call order or private
   structure. No test that mirrors the code, repeats another, or exists to raise coverage.
6. **No production changes.** If a behaviour cannot be tested without changing the code, leave it untested and list
   it under `discovered` as a follow-up; do not change the code to suit a test. If a test exposes a defect, record it the same
   way and do not fix it here.

Nobody is there to ask. If the behaviour to pin is ambiguous, test what the code and docs currently promise and list the
choice in `questions` with `blocking: false`. In your report, give each new test with the command that runs it and the
failure it shows when the behaviour breaks.
