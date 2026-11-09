---
id: prompt-management
title: Managed production prompts
severity: High
paths:
  - "nidai/**"
  - "services/**"
  - "projects/**"
---

For changed production LLM instructions, check that prompts use the repository's managed prompt mechanism instead of embedding new prompt bodies in application code. Trace the actual consumer and configuration. Test fixtures, examples, logging strings, and serialization scaffolding are not production prompts. Cite the exact changed prompt and owning consumer for a violation. Existing untouched prompts are outside this MR's scope.

Use the repository's current prompt-management documentation and established nearby implementation to determine the expected mechanism; do not invent an API or require unrelated migrations.
