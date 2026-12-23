# backend

Services, APIs, jobs and business rules.

- `tests-pass` (R1: test, command): The tests of the changed behavior were run on the final code and pass.
- `input-errors` (R2: test): Invalid, missing and oversized inputs give the documented error.
- `api-contract` (R2: test, review): Callers of a changed interface were found and still work, or the break is documented.
- `access` (R3: test): A caller without the right to do so is refused, including on the data of another user.
- `regression` (R3: test, command): The existing tests of the modules that use the changed code pass.
- `concurrency` (R3: test, review): Two simultaneous or repeated calls do not lose or duplicate anything.
- `observable` (R3: command, review): A failure can be understood from the logs, which contain no secret or personal data.
- `failure` (R4: test, command): A failure in the middle of the operation was provoked, and the state left behind is correct.
- `rollback` (R4: test, command): The way back to the previous version is written and was tried.
