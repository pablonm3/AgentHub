---
run_id: <feature>_<n>
step: "10"
skill: code-review
version: <k>
counts: { critical: 0, high: 0, medium: 0, low: 0 }
summary: <one line, e.g. "2 high, 5 medium; AC3 not satisfied">
---
# <feature> — code review (v<k>)

Comparison: `origin/<base_branch>...HEAD` at `<sha>`.

## Findings
Sorted by severity, then confidence. One heading per finding, exactly `### [SEVERITY] title`.
A finding from a failing answer to the five questions (see Test assessment) is always `[HIGH]` with `category: unit tests`: one per test, question 2 once per rule. Step 12 applies it.

### [HIGH] <title>
- location: `path/file.py:123`
- category: bug risk | requirements | modularity/readability | unit tests | frontend compatibility
- evidence: concrete trigger or execution path
- impact: …
- remediation: smallest practical fix

### [HIGH] <test name>: fails question <n> (and <m>) of the five questions
- location: `path/test_file.py:45`
- category: unit tests
- evidence: each failed question, word for word, and what in the test or the diff gives the failing answer
- impact: …
- remediation: remove | change: <what to change>

### [MEDIUM] <title>
…

## Requirements coverage
| AC | status | evidence |
|---|---|---|
| AC1 | satisfied / not satisfied / not verifiable | … |

## Test assessment
The five questions, numbered, word for word as in the skill. A failing answer is `no` to 1, 2 or 3 and `yes` to 4 or 5.

| test | rule | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| `path/test_file.py::test_name` | the rule it protects | yes | no: no invalid input | yes | no | cannot tell: <reason> |

One row per unit test the diff adds; `not applicable` and `cannot tell` carry a one-line reason. When the diff adds no unit test, write `No unit test added.` in place of the questions and the table.

Then: tests changed, redundant or low-value tests, gaps, commands run and results.

## Frontend compatibility
Table when applicable, otherwise `Not applicable.`

## Review notes
Non-blocking suggestions, residual risks, review limitations.

## Run cost
- project runs:    none
