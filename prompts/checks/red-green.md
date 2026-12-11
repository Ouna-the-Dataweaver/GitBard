---
id: red-green
title: Red / green evidence
severity: High
---

Default to NOT APPLICABLE. Apply this check only if an explicit pinned repository instruction or custom check requires red/green baseline proof for this change. Cite the exact policy obligation; this built-in check is not itself such an obligation. Do not infer it from a test-first commit title or a general request for good tests.

When required, verify relevant tests fail for the intended reason on the pre-change implementation and pass on the reviewed head. Record tests, revisions, commands and outcomes. A green pipeline alone does not establish the red baseline. Missing required evidence is UNVERIFIED, not a fabricated defect. Honor repository exemptions for chores and refactors. Prefer existing evidence; reproduce only when useful and within the detection budget. Do not add missing-baseline noise to reports where this check is not applicable.
