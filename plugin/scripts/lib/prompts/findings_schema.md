## Output schema (exactly this JSON, in one ```json block, nothing after it)
```json
[
  {
    "id": "R1",
    "severity": "high|medium|low",
    "claim": "one sentence: what is wrong and why it matters",
    "location": "path/relative/to/repo.py:LINE",
    "reproduction": {"type": "test|command|input", "content": "..."},
    "confidence": 0.0
  }
]
```
- "test": the complete content of one test file for the project's framework that FAILS on the
  current code and passes once the defect is fixed.
- "command": one shell command, run from the repository root in a scratch copy, that exits
  non-zero while the defect is present. No installs, no network, no deletions.
- "input": the concrete input and the wrong output you expect, when no executable form exists.
- Use null for "reproduction" only when none is possible.
- "confidence" is your honest probability, 0 to 1, that the claim is true as stated.
An empty list [] means no findings. That is a correct answer when you found nothing.
