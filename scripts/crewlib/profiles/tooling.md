# tooling

Scripts, hooks, build, CI and developer tools.

- `tests-pass` (R1: test, command): The tests of the changed behavior were run on the final code and pass.
- `real-run` (R2: command): The tool was run for real, not only its tests, and its output was read.
- `exit-status` (R2: test, command): Failures give a non-zero status and a message that says what to do.
- `platforms` (R2: test, command, review): Windows, macOS and Linux differences (paths, encoding, line ends) are handled.
- `rerun` (R3: test, command): A second run, or a run after an interruption, gives the same result.
- `least-access` (R3: review): Only the needed permissions, files and secrets are used, and no secret is printed.
- `regression` (R3: test, command): The existing tests of the modules that use the changed code pass.
- `failure` (R4: test, command): A failure in the middle of the operation was provoked, and the state left behind is correct.
- `rollback` (R4: test, command): The way back to the previous version is written and was tried.
