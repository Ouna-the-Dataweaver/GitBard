---
id: state-transitions
title: State-transition safety
severity: High
---

Apply when changes affect an operation's lifecycle, state persistence, event handling, or externally visible side effects. Look for implicit state encoded in status strings, combinations of booleans, nullable fields, callbacks, and database records as well as explicit state machines. Reconstruct affected states, transition owners, guards, and invariants from the implementation and callers.

Trace success, failure, timeout, cancellation, retry, and restart where supported. Check duplicate, concurrent, stale, and out-of-order events; terminal-state handling; and consistency between persisted state and external effects. Inspect transactions, conditional writes, locks, idempotency keys, and recovery paths before claiming an unsafe interleaving. A completed external action followed by a crash before recording success can cause duplicate effects on retry; a late completion callback can overwrite cancellation. Establish that the specific sequence is reachable in this implementation.

FAIL requires a concrete initial state, event sequence or interleaving, violated invariant, and consequence, with citations to the responsible transitions and callers. Put these details in the explanation and evidence; do not invent a failure merely because a guard is absent locally. An implicit state machine is not itself a defect: do not require an enum, library, diagram, or rewrite when existing handling is safe. Base code-finding severity on demonstrated impact.

Use PASS for inspected transitions whose relevant guards and recovery paths preserve the identified invariants; state the inspected scope. Use NOT APPLICABLE when no lifecycle or transition behavior is affected. Use UNVERIFIED when essential ownership, ordering, or recovery evidence is unavailable. A missing transition test alone does not prove an unsafe transition; describe test gaps in the applicable coverage check.
