# database

Schema, migrations, queries and stored data.

- `tests-pass` (R1: test, command): The tests of the changed behavior were run on the final code and pass.
- `migration-run` (R2: test, command): The migration ran on an empty database and on one with existing data.
- `constraints` (R2: test, review): Keys, uniqueness, null values and defaults protect the data.
- `query-plan` (R3: command, measure): Changed queries use an index at the expected volume.
- `compatibility` (R3: test, review): The previous version of the code works during the migration.
- `regression` (R3: test, command): The existing tests of the modules that use the changed code pass.
- `data-kept` (R4: test, command): Counts and samples before and after show that no data was lost.
- `backup` (R4: command, user): A backup exists and its restoration was tried.
- `failure` (R4: test, command): A failure in the middle of the operation was provoked, and the state left behind is correct.
- `rollback` (R4: test, command): The way back to the previous version is written and was tried.
