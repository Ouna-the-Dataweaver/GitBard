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

No shell aliases or changes to your personal `glab` login are needed. `/review` launches `glab` with an isolated configuration directory and the explicit service token. Jira is disabled; unavailable references appear as coverage limitations. Nothing falls back to personal Jira/MCP credentials.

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

### Service and webhook

Configure a GitLab project webhook to `https://your-service/webhook`, with comment events enabled and the configured secret. The new path returns HTTP 202 after durable enqueueing. Run **one application worker per state directory**; a file lock rejects competing workers. Use `uv run --frozen uvicorn app:app --reload --port 8585` for development only.

The built dashboard is served at `/admin`. It shows recent runs, stage outcomes, findings, evidence checks, retained Markdown and cancellation controls. The visual pipeline editor is no longer the main screen; the legacy editor source/API remains during migration.

## Repository policy

Configuration is read from the canonical MR diff's pinned **target revision**, so an MR cannot disable checks for its own review. Policy changes take effect after merging. Existing root and ancestor `AGENTS.md` files are included with their scope. Optional files:

```text
.gitbard/
  config.yaml
  instructions.md
  checks/
    prompt-management.md
```

OpenCode's built-in `read` tool is disabled because it can automatically promote nested head-revision `AGENTS.md` files into instructions. Reviewers use shell reads for file contents and receive trusted instructions only through the pinned policy context. Proposed instructions remain reviewable as ordinary data.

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
validation_seconds: 180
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

Repository checks replace built-ins with the same ID; new IDs add checks. `paths` scopes a check to matching changed paths. Built-ins live in [prompts/checks](prompts/checks) and cover issue #282: production prompt management, prompt version/label updates, meaningful red/green evidence, specification examples and regression inclusion in normal CI. Repositories can override or disable each check. See [the nidai example](examples/nidai/.gitbard/config.yaml), including Langfuse-specific checks. It is an example to install in nidai, not an active change to that repository.

Three additional built-ins check documentation consistency (`documentation-consistency`, Medium), state-transition safety (`state-transitions`, High), and compatibility/rollout (`compatibility-rollout`, High). They apply to affected behavior, not every change: internal refactors need no automatic documentation edit, implicit state machines need no mandatory rewrite, and compatibility follows the repository's supported deployment contracts. Findings require a concrete mismatch or reachable failure sequence; unavailable evidence is `UNVERIFIED`. Check priorities are separate from code-finding severity, which follows actual impact. Override or disable these checks by ID using the same repository policy mechanism.

The investigator also traces execution ownership, concurrency, backpressure, and resource cleanup on failure/cancellation. The independent verifier checks those mechanisms and existing mitigations. Static evidence can establish defects without load tests; these checks remain review results, not automatic merge gates.

## Review stages and evidence

1. Verify the technical account and collect the canonical MR diff, discussion, commits, linked GitLab issues and CI for the exact head revision.
2. Check out that pinned revision and load target-branch policy. Optionally prepare the test environment with configured commands.
3. Investigate changes, following existing author/CI evidence first. Reproduce selectively within the requested validation budget.
4. Run a separate verification agent over the candidates and evidence. Verification inspects detector tool events and code; it does not repeat test runs.
5. Validate every decision and evidence reference, suppress rejected/unverified findings, cap findings by severity, and update the single MR note. If the head moved, label the report superseded.

The public summary is generated from the reconciled findings and policy results; the change inventory comes from the canonical diff. Investigator summaries, walkthroughs and unconfirmed limitations stay in draft artifacts. The verifier must carry forward genuine coverage limitations. Findings can reference the head or the pinned base (`side: base`, `repo-base:<path>`), allowing deleted-file regressions to link to the old file and line.

Each policy check has `PASS`, `FAIL`, `NOT APPLICABLE` or `UNVERIFIED`, with an explanation and evidence. Missing checks or unsupported pass/fail claims become `UNVERIFIED`. A green pipeline on a different revision is not evidence for the reviewed head. Chores do not require redundant new tests; repository-specific refactoring exceptions apply. Prompt deployment labels are distinct from GitLab labels.

Runs retain context, policy revision, model metadata, agent events, draft, verification and final JSON/Markdown under `.gitbard-data/runs/<id>/`. SQLite stores queue and stage state. Checkouts are removed after execution. Active runs interrupted by a restart are marked interrupted; queued runs remain queued. Request a new `/review` to retry. Artifacts may contain private repository content; retain the state directory under the service account and apply your own retention policy.

Overall process deadlines, output limits and cancellation are enforced by the host. OpenCode also receives a [turn limit](https://opencode.ai/docs/agents/#max-steps): 16 investigation turns and 10 verification turns by default, configurable with `GITBARD_REVIEW_MAX_STEPS` and `GITBARD_VERIFICATION_MAX_STEPS` (2–60). The agent must finish with structured results and mark unfinished checks UNVERIFIED. Partial process output is retained on timeout or cancellation. Selective test budgets are also communicated to the agent; this is not a per-tool sandbox. Agent shell commands run as the service OS user. Config isolation prevents accidental personal connections, but does not provide filesystem or network isolation against malicious repository code. A dedicated OS user/container can be added without changing the reviewer core.

## Development and validation

```bash
uv run --frozen pytest tests/ -q
cd ui
npm run build
```

GitLab CI runs both checks. Backend tests cover command migration, pinned policy, wrong-account refusal, credential isolation, queue recovery and deduplication, bounded processes, canonical diff consistency, structured verification and complete fake-GitLab review runs (including stale heads, failed publishing and modified checkouts). They do not call a real model or post live comments.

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
