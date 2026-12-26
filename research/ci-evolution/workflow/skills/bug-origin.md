---
name: bug-origin
description: Explain whether a code update caused each reported bug.
---

# Report the origin of code bugs

Compare old-source/ and new-source/, using update.patch if present. Label each code bug once:

- `PRE_EXISTING`: the same failure was possible before. Note if it became more likely.
- `NEWLY_EXPOSED`: the update opened the first path to an unchanged faulty operation, for example by relaxing a guard.
- `INTRODUCED`: the update added the faulty operation or broke a required caller obligation, such as a documented precondition.
- `UNKNOWN`: the evidence does not distinguish these cases.

Give a short reason with evidence from the two revisions, or say what is missing. Say what you inferred from the code. Only claim a test ran if you ran it or have an explicit test result. A description of the failure alone is not a test result. A new TLC violation alone does not show that the update caused the bug.

Count each root cause once, even when several properties fail. Exclude model mistakes, property mistakes and gaps in checking. Keep the first-line status required by your step.

- For BUGS, reassess the findings in known.md together with your own. Give counts for all four origins just below the status.
- For NO BUGS, omit the counts.
