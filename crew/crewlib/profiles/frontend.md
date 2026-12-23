# frontend

Screens, components and what the user does with them.

- `tests-pass` (R1: test, command): The tests of the changed behavior were run on the final code and pass.
- `rendered` (R1: screenshot, user): The changed screen was opened in a browser or on a device and looks as intended.
- `states` (R2: test, screenshot): Loading, empty, error and long-content states are handled and were seen.
- `responsive` (R2: screenshot, user): The screen works at mobile, tablet and desktop widths.
- `keyboard-a11y` (R2: test, command, review): Keyboard use, visible focus, labels and contrast are correct.
- `console-clean` (R2: command, screenshot): No new error or warning in the console while using the screen.
- `reduced-motion` (R3: test, screenshot, review): Every animation has an equivalent when reduced motion is asked for.
- `regression` (R3: test, command): The existing tests of the modules that use the changed code pass.
- `failure` (R4: test, command): A failure in the middle of the operation was provoked, and the state left behind is correct.
- `rollback` (R4: test, command): The way back to the previous version is written and was tried.
