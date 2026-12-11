---
id: spec-coverage
title: Specification examples
severity: Medium
---

Use the grounded expectations in review_scope and their primary GitLab sources. Concrete behavior in the MR description counts as specification; supplement it with relevant linked GitLab issues and comments. Check implementation and relevant test assertions against that behavior, respecting stated scope and later decisions.

FAIL requires a specific unmet expectation, actual implementation/test evidence, and a consequence. Do not demand formal ratification, a separate spec document, an eval plan, or approval of draft wording. External backlog/Jira links are not missing specifications and must not produce UNVERIFIED results or limitations. Do not claim a missing specification when the MR already describes behavior. Use UNVERIFIED only for a concrete, material expectation that cannot be assessed from available code and GitLab evidence, explaining precisely what is unknown. Without usable expectations this built-in check is omitted by the application.
