# GitBard

GitLab merge-request reviews with repository-owned policy, evidence checks and an independent verification pass. OpenCode runs the investigation; GitBard collects context, validates structured results and maintains one progress/report note per run.

## Migration commands

| Command | Behavior |
| --- | --- |
| `/review` | New queued reviewer, repository policy, structured findings and policy checks |
| `/oc_deepreview` | Existing preparation + deep-review workflow, retained during tuning |

`/oc_review`, `/oc_ask` and bot mentions no longer trigger work. Put `/review` at the start of a line outside a fenced code block in an MR comment. Additional text can focus the review. Duplicate deliveries of the same note/body reuse the queued run; a new comment or edited body starts another run. Both reviewers can be requested on the same MR for comparison.

## Setup

Requires Python 3.12+, `uv`, Git, `glab`, and OpenCode v2 (`run --standalone --auto --format json`). Node 22+ is needed to build the dashboard.

```bash
cp .env.example .env
uv sync --frozen --group dev
cd ui
npm ci --ignore-scripts
npm run build
cd ..
./run.sh
```

Configure these values in `.env` or the service environment:

- `GITLAB_URL`: HTTPS origin of the GitLab instance.
- `GITBARD_GITLAB_TOKEN`: token belonging to the technical account, with API and repository access for the projects being reviewed. Every new run checks `/user` and refuses another account.
- `GITBARD_BOT_USER`: defaults to `ais-bugbard`.
- `WEBHOOK_SECRET`: optional GitLab webhook secret, validated when set.
- `GITBARD_ADMIN_TOKEN`: optional bearer token protecting both new and existing admin APIs. Enter it in the dashboard; it stays in page memory.

No shell aliases or changes to your personal `glab` login are needed. `/review` launches `glab` with an isolated configuration directory and the explicit service token. External context is limited to the MR and directly linked issues/comments on the configured GitLab host. Jira/backlog links are not fetched and do not produce missing-spec warnings. Nothing falls back to personal Jira/MCP credentials.

The legacy `/oc_deepreview` still uses `GITLAB_PAT`, `GITLAB_USER` and the existing OpenCode runtime. Configure those with the intended legacy service credentials; the new isolation mechanism applies to `/review` only.

### Model-provider authentication

The new agent has separate XDG configuration, data, cache and state under `GITBARD_STATE_DIR/opencode` (default state directory: `.gitbard-data` next to `app.py`). It does not inherit your personal OpenCode login or MCP settings. Authenticate the provider once under the service OS account with those same directories:

```bash
GITBARD_STATE_PATH="${GITBARD_STATE_DIR:-$PWD/.gitbard-data}"
mkdir -p "$GITBARD_STATE_PATH/opencode/"{config,data,cache,state}
XDG_CONFIG_HOME="$GITBARD_STATE_PATH/opencode/config" \
XDG_DATA_HOME="$GITBARD_STATE_PATH/opencode/data" \
XDG_CACHE_HOME="$GITBARD_STATE_PATH/opencode/cache" \
XDG_STATE_HOME="$GITBARD_STATE_PATH/opencode/state" \
OPENCODE_DISABLE_PROJECT_CONFIG=true OPENCODE_PURE=true \
opencode auth login --standalone
```

For OpenCode v2, credentials are managed by its credential store; copying an old
`auth.json` is insufficient. To reuse a provider already connected on this host,
export only that integration and pipe it directly into the isolated import:

```bash
opencode auth export 'Z.AI Coding Plan' --standalone | \
  XDG_CONFIG_HOME="$GITBARD_STATE_PATH/opencode/config" \
  XDG_DATA_HOME="$GITBARD_STATE_PATH/opencode/data" \
  XDG_CACHE_HOME="$GITBARD_STATE_PATH/opencode/cache" \
  XDG_STATE_HOME="$GITBARD_STATE_PATH/opencode/state" \
  OPENCODE_DISABLE_PROJECT_CONFIG=true OPENCODE_PURE=true \
  opencode auth import --standalone
```

The export contains secrets: keep it in the pipe, never print it or add it to a
log. Use the exact integration name shown by `opencode auth list`.

Alternatively, name only the required provider environment variables in `GITBARD_AGENT_ENV_ALLOWLIST`, for example `ZAI_API_KEY`. GitLab, Jira, OpenCode configuration and XDG overrides cannot be passed through that list. Select models with `GITBARD_REVIEW_MODEL` and `GITBARD_VERIFICATION_MODEL`, falling back to `OPENCODE_MODEL`. `OPENCODE_COMMAND` can select a service-owned executable or wrapper.

Self-hosted OpenCode v2 providers belong in the service-owned
`GITBARD_STATE_DIR/opencode/config/opencode/opencode.json`, under `providers`.
OpenCode merges these provider definitions with GitBard's per-pass agent and
permission configuration. Select them with `provider-id/model-id` in the two
review model overrides. Add only the intended provider definitions to this file;
the review runtime continues to use its isolated configuration and credentials.

### Service and webhook

Configure a GitLab project webhook to `https://your-service/webhook`, with comment events enabled and the configured secret. The new path returns HTTP 202 after durable enqueueing. Run **one application worker per state directory**; a file lock rejects competing workers. Use `uv run --frozen uvicorn app:app --reload --port 8585` for development only.

The built dashboard is served at `/admin`. It shows recent runs, stage outcomes, findings, evidence checks, retained Markdown and cancellation controls. The visual pipeline editor is no longer the main screen; the legacy editor source/API remains during migration.

`./run.sh` runs the server under a process observer. Persistent diagnostics live in
`GITBARD_STATE_DIR` (default `.gitbard-data`):

- `service.log`: UTC timestamps, process/thread IDs, startup and shutdown phases,
  review/stage progress, exception tracebacks, and a heartbeat every 30 seconds.
  Heartbeats include memory usage, available cgroup memory/OOM counters, event-loop
  responsiveness, worker health, and the active run/stage.
- `launcher.log`: server PID, received/forwarded `SIGTERM`, `SIGINT` and `SIGHUP`,
  exit code/signal (including `SIGKILL`), uptime, and resource counters at exit.
- `console.log`: captured server stdout/stderr, including early import failures.
- `crash.log`: native fatal-error tracebacks and all-thread dumps. Send
  `kill -USR1 <server-pid>` to append a thread dump without stopping the server.
- `launcher-state.json`: last launch/exit record. A new launch reports a previous
  observer that disappeared without recording an exit.

The first three logs rotate at 10 MiB with five backups each. Configure verbosity
with `GITBARD_LOG_LEVEL` and heartbeat frequency with `GITBARD_HEARTBEAT_SECONDS`.
Configured token/password/secret values are redacted from formatted logs; crash
dumps contain thread stacks without local variables. Running Uvicorn directly
still enables application diagnostics, but bypasses the process observer and its
signal/exit records. A host crash or killing both observer and server cannot log
its own final event; the last heartbeat and unfinished launch record remain.
To detach from an SSH terminal, use
`nohup ./run.sh > .gitbard-data/bootstrap.log 2>&1 < /dev/null &`
after creating the state directory. The observer records exits but does not
automatically restart the server.

On Linux with a user systemd manager, run outside the terminal/coding session's
process scope with:

```bash
systemd-run --user --unit=gitbard --working-directory="$PWD" \
  --setenv="PATH=$PATH" --property=KillMode=mixed \
  --property=TimeoutStopSec=45s "$PWD/run.sh"
systemctl --user status gitbard
```

This also records service-manager stop/failure events in
`journalctl --user -u gitbard`. Stop it with `systemctl --user stop gitbard`.
The transient unit must be recreated after a reboot; it does not enable boot-time
startup or automatic restarts.

## Repository policy

Configuration is read from the canonical MR diff's pinned **target revision**, so an MR cannot disable checks for its own review. Policy changes take effect after merging. Existing root and ancestor `AGENTS.md` files are included with their scope. Optional files:

```text
.gitbard/
  config.yaml
  instructions.md
  checks/
    prompt-management.md
```

Reviewers receive only GitBard's local `read`, `search` and `files` tools, served over MCP with no network or shell operations. They can inspect tracked head/base code and collected evidence, with bounded output and explicit pagination. Absolute paths, traversal, untracked files and escaping symlinks are rejected. Built-in shell, web, file and agent tools are disabled. The local tools never auto-load proposed `AGENTS.md`; trusted instructions come only from pinned policy. GitLab credentials stay with the host collector/publisher.

Example `.gitbard/config.yaml`:

```yaml
version: 1
instruction_files:
  - tests/README.md
exclude:
  - '**/node_modules/**'
  - '**/vendor/**'
  - '**/generated/**'
max_findings: 8
# validation_seconds is accepted for legacy config compatibility; agents are read-only.
# model: provider/model
# verification_model: provider/model
# check_overrides:
#   prompt-label: false
# Optional commands from trusted target policy, each an argv array:
# preparation_commands:
#   - [uv, sync, --frozen]
# preparation_seconds: 180
```

Explicit `instruction_files` must exist at the policy revision. `exclude` replaces the default list. Preparation is opt-in, bounded, recorded as evidence and may not change tracked files. The new reviewer does not automatically execute `.gitbard.sh` or install dependencies. Policy and context limits cause explicit failures instead of silently discarding information.

Checks are Markdown with YAML front matter:

```markdown
---
id: domain-validation
title: Domain validation
severity: High
paths: ['src/domain/**']
---
Verify changed domain invariants against the specification and existing tests.
Cite the violated rule and a concrete input that demonstrates the problem.
```

Repository checks replace built-ins with the same ID; new IDs add checks. `paths` scopes a check to matching changed paths. Built-ins live in [prompts/checks](prompts/checks) and cover production prompt management, prompt version/label updates, specification examples and behavioral test coverage. The existing `ci-regression` ID is retained for configuration compatibility, but now assesses test assertions and relevant failure cases. GitLab owns build, lint, type, test-execution and coverage gates; the reviewer inspects CI/discovery wiring only when changed or needed to support a concrete finding. The `red-green` check is NOT APPLICABLE unless pinned repository policy explicitly requires baseline proof. Missing CI reports or a baseline are not routine review failures. Repositories can override or disable each check. See [the nidai example](examples/nidai/.gitbard/config.yaml), including Langfuse-specific checks. It is an example to install in nidai, not an active change to that repository.

Three additional built-ins check documentation consistency (`documentation-consistency`, Medium), state-transition safety (`state-transitions`, High), and compatibility/rollout (`compatibility-rollout`, High). They apply to affected behavior, not every change: internal refactors need no automatic documentation edit, implicit state machines need no mandatory rewrite, and compatibility follows the repository's supported deployment contracts. Findings require a concrete mismatch or reachable failure sequence; unavailable evidence is `UNVERIFIED`. Check priorities are separate from code-finding severity, which follows actual impact. Override or disable these checks by ID using the same repository policy mechanism.

The investigator also traces execution ownership, concurrency, backpressure, and resource cleanup on failure/cancellation. The independent verifier checks those mechanisms and existing mitigations. Static evidence can establish defects without load tests; these checks remain review results, not automatic merge gates.

## Review stages and evidence

1. Verify the technical account and collect the canonical MR diff, discussion, commits, linked GitLab issues and CI for the exact head revision.
2. Check out that pinned revision and load target-branch policy. Optionally prepare the test environment with configured commands.
3. Select a route in one tool-free model call (at most 90 seconds), reading up to 50 KB of GitLab text with the MR first. Concrete behavior in the MR counts as a specification; a formal template or separate issue is unnecessary. The selector returns verbatim expectations, and the host validates each quotation against the supplied text. Originals remain in the evidence packet.
4. **With specification:** investigate implementation and tests against those expectations, plus correctness and applicable repository checks. **Without specification:** review correctness, regressions and supported contracts; omit the built-in `spec-coverage` check. Absence of a spec is normal, not a finding. Explicit repository-defined checks remain enabled in either route.
5. Independently verify candidates and applicable checks using scoped read-only tools and recorded preparation/CI evidence. Agents cannot execute tests, fetch external references or search unrelated environments.
6. Validate every decision and evidence reference, suppress rejected/unverified findings, cap findings by severity, and update the single MR note. If the head moved, label the report superseded.

The selected route, rationale and quoted expectations are retained in `scope.json`, `policy.json`, `pipeline.json` and the evidence index. A malformed or ungrounded routing response fails the scope stage rather than silently declaring that no specification exists. A bare external link does not establish missing requirements. GitLab issue collection errors are retained as reference collection notes; a reviewer may identify a specific consequential uncertainty, but must not turn integration availability into a policy failure.

The scoped runtime loads `review-detect-scoped.md`, `review-verify-scoped.md` and route-specific instructions. Legacy prompt filenames and the legacy built-in spec-check file are retained so an already-running worker can finish with its original prompts; the new loader substitutes `review-spec-coverage.md`. Restart/deploy the service after its active reviews finish to activate the new runtime.

The public summary is generated from the reconciled findings and policy results; the change inventory comes from the canonical diff. Investigator summaries, walkthroughs and unconfirmed limitations stay in draft artifacts. The verifier must carry forward genuine coverage limitations. Findings can reference the head or the pinned base (`side: base`, `repo-base:<path>`), allowing deleted-file regressions to link to the old file and line.

Each new run retains `evidence/index.json` and separate source, diff and pinned-instruction files. Issue descriptions, discussion bodies and diffs are preserved without shortening. CI metadata is normalized to relevant job/pipeline fields; `context.json` retains the raw archive. Agents start at the index and read targeted files, avoiding whole-context output truncation. CI collection gaps are recorded separately and do not automatically become public review limitations.

Verification instructions require direct inspection of primary evidence for accepted findings and PASS/FAIL checks, with specific lines, fields or assertions in citations. Detector summaries and diffstats do not count as independent inspection. Unfinished inspection stays UNVERIFIED; a clipped tool response must be reread before claiming a source is missing. These are agent obligations, not a mechanical proof of comprehension: reconciliation validates references and locations, and live quality evaluation remains necessary. Reports keep verified findings and demonstrated policy failures prominent. Unverified, passed and non-applicable checks are retained in expandable coverage details; unverified counts do not dominate the summary. Investigation and verification each have a 50-turn default allowance, with one bounded continuation on exhaustion.

Each policy check has `PASS`, `FAIL`, `NOT APPLICABLE` or `UNVERIFIED`, with an explanation and evidence. Missing checks or unsupported pass/fail claims become `UNVERIFIED`. A green pipeline on a different revision is not evidence for the reviewed head. Chores do not require redundant new tests; repository-specific refactoring exceptions apply. Prompt deployment labels are distinct from GitLab labels.

Duplicate verifier check IDs make only the affected check `UNVERIFIED`; they do
not discard verified findings or prevent the report from being published. Unknown
or disabled check IDs are ignored with a visible coverage limitation. Original
verifier results remain in `verification.json`, and warnings are logged. Finding
decisions and evidence still require validation before publication.

Runs retain context, selected review scope, policy revision, model metadata, agent events, draft, verification and final JSON/Markdown under `.gitbard-data/runs/<id>/`. SQLite stores queue and stage state. Checkouts are removed after execution. Active runs interrupted by a restart are marked interrupted; queued runs remain queued. Request a new `/review` to retry. Artifacts may contain private repository content; retain the state directory under the service account and apply your own retention policy.

Overall process deadlines, output limits and cancellation are enforced by the host. OpenCode also receives a [turn limit](https://opencode.ai/docs/agents/#max-steps): 50 investigation turns and 50 verification turns by default, configurable with `GITBARD_REVIEW_MAX_STEPS` and `GITBARD_VERIFICATION_MAX_STEPS` (2–60). The agent must finish with structured results and mark unfinished checks UNVERIFIED. Partial process output is retained on timeout or cancellation. Agent dynamic-validation allowances are zero; legacy validation budget fields remain accepted for configuration compatibility. Only explicitly configured target-policy preparation commands execute on the host, under the existing timeout and integrity checks. The scoped tool API restricts model actions; the OpenCode process still needs provider access and is not an OS sandbox. Keep its service-owned provider configuration trusted.

When runtime events show that a pass used its full turn allowance, GitBard resumes that exact OpenCode session once, with up to 10 additional turns and at most 300 seconds **within the original agent/run deadlines**. This is a continuation of the same investigation or verification pass, not a split review. It focuses on unfinished inspection and returns a complete replacement result. Recovery uses static inspection only; it does not renew the dynamic-test budget. Earlier finding, decision and check IDs must remain present. If the replacement is malformed or omits earlier items, a valid initial partial result is retained with an explicit limitation. Missing/ambiguous session IDs or exhausted time skip continuation; cancellation and process errors still stop the run. An invalid result with no valid fallback still fails rather than publishing unsupported conclusions.

Recovery retains `<role>-initial.*`, `<role>-recovery.*` and a recovery diagnostic; the canonical `<role>.events.jsonl` includes both attempts for downstream verification. Metadata records actual turns and the recovery outcome, and the public report discloses recovery or its omission. Any remaining inspection gaps stay explicit. A second turn-limit continuation is never started.

Malformed JSON with complete scalar values gets at most one formatting-only recovery attempt using the same model, with tool permissions denied, two turns, and at most 180 seconds within the original agent/run deadlines. Recovery may change only JSON punctuation and whitespace: every key and scalar must remain byte-for-byte identical and in order. The result must satisfy the strict schema, without duplicate keys or dropping unknown fields, and still passes normal reconciliation. Incomplete strings, invalid verdicts and other semantic errors are not repaired. Any tool-use event invalidates recovery (the installed runtime still advertises its built-in skill tool despite the disabling configuration). Both attempts and validation diagnostics are retained; successful recovery is disclosed in the report. If recovery fails, the run remains visibly failed instead of publishing an unverified result.

## Development and validation

### Inspect the pipeline

The read-only inspection command describes the same stage definitions used by
the executor. Execution checks stage order against that definition. It never
starts a worker, invokes a model, runs preparation commands, or contacts GitLab.

```bash
# Default flow, models, budgets and built-in checks
uv run --frozen python scripts/describe_review.py
uv run --frozen python scripts/describe_review.py --format json
uv run --frozen python scripts/describe_review.py --format mermaid > /tmp/review.mmd

# Include service settings explicitly (.env is not loaded automatically)
uv run --frozen python scripts/describe_review.py --env-file .env

# Resolve repository policy at a trusted target commit for specific changed paths
uv run --frozen python scripts/describe_review.py --repo /path/to/repository \
  --revision main --changed-path src/worker.py --changed-path tests/test_worker.py

# Inspect retained settings and actual outcomes, without rerunning anything
uv run --frozen python scripts/describe_review.py --run latest
uv run --frozen python scripts/describe_review.py --run FULL_RUN_ID \
  --state-dir /var/lib/gitbard --format mermaid
```

Mermaid output can be pasted into a Mermaid viewer or a Markdown `mermaid` code
block. Text and JSON also show resolved policy paths, instruction files, check
overrides, enabled checks and settings. With no repository, those settings are
defaults for the supplied environment; target policy and preparation remain
unresolved. `--revision` is the trusted target revision, not the MR head, and
`--changed-path` can be repeated. Existing environment variables take precedence
over `--env-file`. Command arguments and instruction contents are omitted from
inspection output; known credential values are redacted.

New runs retain `pipeline.json` with their stage definition and resolved settings.
Preparation skips and reconciliation are now explicit recorded stages; integrity
guards remain part of workspace/preparation/agent stages. Saved-run inspection
uses the retained definition, never today's settings. Older runs without this
snapshot show only recorded stages and available policy/model metadata; missing
budgets or skipped steps remain unknown. Active runs may advance while their
database state and artifacts are being read.

### Run checks

```bash
uv run --frozen pytest tests/ -q
cd ui
npm run build
```

Backend tests cover command migration, pinned policy, wrong-account refusal, credential isolation, queue recovery and deduplication, bounded processes, canonical diff consistency, structured verification and complete fake-GitLab review runs (including stale heads, failed publishing and modified checkouts). They do not call a real model or post live comments.

The reviewer regressions also cover base-side deletions/renames, rejected claims in the public narrative, and token redaction before database persistence and API exposure. An optional installed-OpenCode test uses a local scripted provider to check actual tool availability and nested-instruction isolation, with no real model call:

```bash
GITBARD_TEST_OPENCODE=1 uv run --frozen pytest tests/test_opencode_policy_runtime.py -q
```

For quality tuning, compare `/review` and `/oc_deepreview` on a small agreed set of MRs: a known bug, a clean refactor, a prompt change, a test/CI gap and missing specification access. Record the pinned SHA, expected true findings, false positives, missed issues, check statuses, latency and model usage. Retained artifacts support replay and diagnosis; passing unit tests does not establish model review quality. Live comparisons require service credentials and authorized MRs.

For the additional checks, include stale setup documentation paired with a clean internal refactor; a reachable retry/cancellation race paired with a safely guarded implicit state machine; and an incompatible persisted record or mixed-version rollout paired with a supported coordinated migration. Verify that the negative cases produce no invented obligations or defects. These are suggested quality-evaluation cases, not a claim that live model validation has been completed.

## Code layout

- `src/review/`: reusable queue, policy, evidence, GitLab adapter, agent adapter, verification and reporting.
- `prompts/review-*.md`, `prompts/checks/`: review behavior and editable checks.
- `src/pipelines/`, `opencode.json`: retained legacy deep reviewer.
- `ui/src/Reviews.tsx`: operational dashboard.
- `tests/test_review.py`: new review regression coverage.
