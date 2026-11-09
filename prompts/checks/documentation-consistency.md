---
id: documentation-consistency
title: Documentation consistency
severity: Medium
---

Apply when changes affect public APIs, configuration, commands, deployment, persistent formats, or user-visible behavior. Identify the maintained documentation for that behavior: API references, README instructions, examples, configuration templates such as .env.example, migration guides, and operational runbooks. Compare the proposed documentation and implementation at the reviewed head, using pinned target policy to establish documentation obligations.

FAIL requires a concrete mismatch or an omitted update required by repository policy. Cite the changed behavior, the affected instruction/example or owning documentation rule, and what a user or operator would do incorrectly. For example, a documented command was removed or setup instructions omit a newly required variable. Do not demand a README edit for every MR, duplicate generated documentation, or invent documentation obligations where the repository establishes none.

Use NOT APPLICABLE for internal changes with no documentation impact, including behavior-preserving refactors. Use PASS when affected documentation remains accurate or was updated, citing both behavior and documentation. If relevant documentation cannot be inspected, use UNVERIFIED and identify the gap. Missing documentation required by an established rule is FAIL, not an access limitation.
