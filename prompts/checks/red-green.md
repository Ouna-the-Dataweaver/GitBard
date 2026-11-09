---
id: red-green
title: Red / green evidence
severity: High
---

For bug fixes and new behavior, check author/CI evidence for a relevant test failing for the intended reason on the pre-change implementation and passing on the reviewed head. Record test, revisions, commands and outcomes. Green head CI alone does not prove a red baseline. Chores are exempt from new-test requirements but need focused verification. Follow explicit repo exceptions for behavior-preserving refactors. Prefer existing evidence; reproduce only when useful and within budget.
