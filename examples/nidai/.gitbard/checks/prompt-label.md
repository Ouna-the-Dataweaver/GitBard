---
id: prompt-label
title: Prompt deployment label
severity: Medium
paths:
  - "nidai/**"
  - "services/**"
  - "projects/**"
  - "config/**"
  - ".gitlab-ci.yml"
---

When a prompt contract, prompt template, or prompt consumer changes, trace the effective Langfuse prompt selection and NIDAI_PROMPT_LABEL configuration. Check whether the requested change requires publishing a new prompt version or moving a deployment label. Ask for the specific missing update when required; do not require a label change for every code change.

Use MR evidence and repository configuration first. If the live prompt version/label cannot be established, report UNVERIFIED and explain which mapping must be checked. GitBard currently has no Jira or Langfuse MCP connection; never claim a registry update was checked remotely.
