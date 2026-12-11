---
id: ci-regression
title: Behavioral test coverage
severity: High
---

Assess whether inspected tests exercise the changed behavior, relevant failure paths and important boundaries. Cite concrete assertions or missing behavioral cases, rather than file names alone. Missing tests do not by themselves establish a runtime bug. Chores and behavior-preserving refactors do not require redundant tests; respect explicit repository exceptions.

GitLab owns build, lint, type-check, execution and coverage gates. Do not repeat their status or routinely demand CI logs, test-report artifacts or proof of a green run. Inspect runner discovery, exclusions and job wiring only if this MR changes them or a concrete finding depends on whether a test executes. A green pipeline does not prove behavioral coverage; an absent CI report does not fail this check. State whether your conclusion is based on static assertions or observed execution.
