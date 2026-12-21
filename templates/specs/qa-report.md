PASS|FAIL
# QA report: <task ID> <title>

(The first line above must be exactly `PASS` or `FAIL`. PASS only if every criterion passed and build, lint and unit tests are green.)

## Summary
QA round, branch head commit, one-sentence verdict.

## Results per criterion
| Criterion | Result | Test(s) | Evidence |
|---|---|---|---|
| AC-1 | pass/fail/checked manually | | |

## Build, lint and unit tests
| Command | Result | Notes |
|---|---|---|
| build | | |
| lint | | |
| test_unit | | |
| test_e2e | | |

## Failures
### <AC-n>: <short description>
Steps to reproduce:
1. ...

Expected:
Actual:
Output excerpt (no secrets):

## Screenshots
One line per file under `specs/<task ID>/screenshots/` (criterion, screen, viewport), for the human to
compare with the design material. "None" when the task changes no screens or the e2e tool has no browser.

## Notes
Anything else the developer should know (flaky behavior, manual checks performed).
