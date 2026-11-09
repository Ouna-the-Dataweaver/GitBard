---
id: compatibility-rollout
title: Compatibility and rollout
severity: High
---

Apply to changes in public APIs, service events, database schemas, persisted state, configuration contracts, or deployment/migration ordering. Identify affected producers, consumers, stored data, and supported deployment/version combinations using repository policy and actual deployment configuration.

Trace old data through new readers and new data through consumers that can still be deployed. Where supported, check mixed-version operation, migration ordering, defaults for existing installations, and rollback after writes or migrations. Inspect adapters, version negotiation, coordinated deployment, and compatibility tests before alleging breakage. Do not assume rolling deployment, indefinite backward compatibility, or reversible migrations are required; honor explicit breaking-change and rollout policy.

FAIL requires a concrete producer/consumer version or existing record/configuration example, the supported deployment sequence that exposes it, and the resulting failure. Cite the changed contract and affected reader, writer, migration, or deployment configuration. Base code-finding severity on impact. A missing test alone is not proof of incompatibility.

Use PASS when inspected compatibility paths or an established coordinated migration satisfy the supported contract. Use NOT APPLICABLE when no external or persisted contract is affected. Use UNVERIFIED when essential consumers, deployment constraints, or migration evidence cannot be inspected; identify exactly what remains unknown.
