# algorithm

Calculations, parsing, ranking and any logic judged by its results.

- `tests-pass` (R1: test, command): The tests of the changed behavior were run on the final code and pass.
- `known-results` (R2: test, command): Results match cases whose answer was obtained another way.
- `limits` (R2: test): Empty, single, huge, duplicate and malformed inputs were tested.
- `cost` (R2: measure, review): Time and memory on the largest realistic input were measured or bounded.
- `precision` (R3: test, review): Rounding, overflow, units and time zones are decided and tested.
- `properties` (R3: test): General rules (order, totals, round trip) hold on many generated inputs.
- `regression` (R3: test, command): The existing tests of the modules that use the changed code pass.
- `failure` (R4: test, command): A failure in the middle of the operation was provoked, and the state left behind is correct.
- `rollback` (R4: test, command): The way back to the previous version is written and was tried.
