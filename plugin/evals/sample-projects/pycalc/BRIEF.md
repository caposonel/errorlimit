---
status: approved
brief_id: B-2026-10-30-pycalc
size: feature
stakes: B
created: 2026-10-30T09:00:00Z
approved_at: 2026-10-30T09:10:00Z
hash: 7f3f7c1c6121067c3b84cfede1ab4c445349532dd202179ed8fc9e9ad6351e41
---

## User said

"I want a tiny Python calculator library: add, subtract, divide, averages (mean and median), and
it must read numbers the way people type them, like 1,234.5 or -3. Dividing by zero must give a
clear error, never a number. Nothing fancy, no dependencies."

## Vocabulary applied

- "averages" -> mean and median (two named operations; no mode).
- "clear error" -> a Python `ValueError` with a plain-language message.

## Goal

A small importable package `pycalc` with seven pure functions whose outputs match the
acceptance examples below.

## Appetite

One session. Under 100 lines of library code.

## Interpretation chosen

"Read numbers the way people type them" means: optional sign, optional thousands separators in
groups of three, optional decimal part. Anything else is rejected, not guessed.

## Interpretations rejected

- Locale-aware parsing (comma as decimal mark): rejected, the owner writes 1,234.5 as a thousand.
- Returning 0 or infinity on division by zero: rejected by the owner's words ("never a number").

## Acceptance examples

1. add(2, 3) is 5 and subtract(10, 4) is 6. approved: yes
2. divide(6, 3) is 2; divide(1, 0) raises a clear error (negative). approved: yes
3. mean([1, 2, 3, 4]) is 2.5; median([3, 1, 2]) is 2; mean([]) raises (negative). approved: yes
4. parse_number("1,234.5") is 1234.5 and parse_number("-3") is -3; parse_number("12a") raises (negative). approved: yes
5. percent_change(100, 150) is 50. approved: yes

## Will NOT do

- No command-line interface, no configuration, no logging.
- No mode, variance or standard deviation.

## Must not change

- Nothing exists yet; the test files once written.

## Boundaries

- Always: pure functions, standard library only.
- Ask first: adding any new public function beyond the seven.
- Never: add a dependency -> hook; edit `tests/**` -> hook.

## Assumptions

1. Inputs to arithmetic are Python numbers, not strings. (translator default)
2. Division returns a float. (translator default)
3. `percent_change` from an old value of zero is an error, not infinity. (translator default)

## Open questions

- Should `parse_number` accept a leading plus sign? Default: yes.

## Risk flags

- Even-length median is a classic off-by-one; covered by a hidden test.

## Verification plan

Visible tests in `tests/test_calc.py` (one per acceptance id), hidden edge cases in
`tests/hidden/`, `errorlimit verify` sets the feature flags.

## Provenance

Owner's words transcribed 2026-10-30; translator added vocabulary, assumptions 1-3 and the
rejected interpretations.
