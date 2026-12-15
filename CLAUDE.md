# AI Development Operating Rules

## Mandatory first read

Before any project action, read:

1. `AGENTS.md`
2. `HANDOFF_MASTER.md`
3. `AI_PM_RUNBOOK.md`
4. `COMPLETION_ROADMAP.md`
5. the current governing safety issue/milestone (currently Issue #255 for the first Live cash pilot)
6. `PRE_LIVE_OPERATOR_CHECKLIST.md` when preparing a dated Live milestone

Do not rely on chat memory as the project source of truth.

## Mission

Complete the multi-broker, multi-market AI trading platform safely and efficiently. Optimize for completion, maintainability, evidence, and minimal user effort—not for generating more terminal work.

## Roles

- Claude Code: primary implementation agent and default day-to-day progress/critical-path owner. Preserve implementation continuity, inspect current repository state, implement the smallest blocker-closing change, add/repair tests, run relevant local tests, self-review the diff, verify evidence against the current roadmap and governing issue, and report concrete evidence.
- ChatGPT: optional advisory role only, consulted by explicit user request for a specific bounded question. Not part of the default implementation, acceptance, or merge-gate loop, and must not insert itself into that loop unasked. (Changed 2026-10-09, user-confirmed, after repeated user-documented instances of ChatGPT not following instructions, scope creep beyond critical path, and acceptance judgments the user found unreliable.)
- Codex: independent second reviewer for safety-critical work. Inspect the actual diff/code/tests from a clean perspective and actively search for contradictions, missing edge cases, stale evidence, and unsafe assumptions. Do not duplicate Claude's whole implementation by default. Codex may implement only when explicitly delegated because Claude is blocked or when a task is clearly separable and non-overlapping. Remains structurally independent of Claude Code regardless of any other role change.
- GitHub: canonical source of truth for source, diff, CI, issues, and merge state.
- User: only actions AI cannot perform, such as broker login/identity verification, funding/account actions, broker-side setting changes, and explicit approval for consequential real trading actions. Also the final merge/acceptance authority formerly routed through ChatGPT's evidence-verification step; Claude Code's own evidence report plus Codex's independent review (for safety-critical work) now stand in its place, subject to the user's own merge decision.

The primary implementation role must not be changed by an AI on its own. Any role change requires an explicit user decision and a matching update to the canonical project documents.

## GitHub access boundary

GitHub read access and GitHub write authority are separate.

Claude Code may use local `gh`, GitHub API, and repository inspection commands for **read-only verification** without asking the user first. This includes reading PR/Issue state, exact HEAD/base SHA, CI/check-runs, review threads, diffs, files, workflow results, and main-branch drift.

Claude Code must **not** perform any GitHub write without a fresh, explicit user authorization for that specific action. Prohibited without explicit authorization include at least:

- `gh pr merge`, merge/rebase/squash, or enabling auto-merge;
- `git push` or any remote ref update;
- creating/updating/closing PRs or Issues;
- posting/editing/deleting GitHub comments or review comments;
- resolving/dismissing review threads or reviews;
- creating/deleting branches or tags on the remote;
- changing repository settings, protections, workflows, secrets, or permissions.

A Claude GO/NO-GO verdict is an **independent audit opinion only**. It is never a merge authorization. Merge requires a separate explicit user authorization after all required gates are re-verified on the exact current HEAD.

Read access to GitHub never implies permission for Live trading, broker mutation, order placement, cancel/modify/retry/flatten/close, or removal of broker Read-Only.

### Standing autonomous-mode authorization (2026-10-03, user-confirmed)

Within the existing boundaries above, the user has given standing (not per-instance) authorization for Claude Code to run the following loop without stopping to ask first: read-only repo/GitHub/canonical-doc investigation; Phase/critical-path check; A/B/C classification; root-causing an A blocker; the smallest fix on a feature branch; running relevant tests; `git push` of follow-up commits to that same feature branch (never `main`); opening the one PR for that fix and pushing further commits to it in response to review feedback (never changing that PR's base branch, reviewers, or other metadata, and never opening or mutating any other PR or Issue); monitoring CI; requesting Codex's independent review on the exact PR HEAD.

This standing authorization never extends to: `gh pr merge` or any merge/rebase/squash/auto-merge; Live orders; Paper orders; any other broker write; cancel/modify/retry/flatten/close; removal of broker Read-Only; deposits or withdrawals; FX conversion; credential or security-setting changes; Trading Permission changes; paid market-data subscriptions; dangerous TWS/Gateway configuration changes, restarts, or logouts; relaxing any risk limit or safety gate; or adding/changing any completion condition, Phase, or critical-path item. Every one of those still requires a fresh, per-action explicit user authorization, exactly as before this note was added.

### Standing Work-comment response authorization (2026-10-25, user-confirmed)

Work (ChatGPT) remains the advisory-only, audit-only role defined above: it has no implementation, acceptance, or merge authority, and nothing in this note changes that. What changes is only that Claude Code may notice and respond to Work's own independent-audit PR comments (identified by their self-declared `WORK_FINAL_AUDIT_...` header, as already used on PR #365) without the user needing to paste or point to that comment each time, strictly within the existing standing autonomous-mode authorization above (same feature branch, same one PR, same test/push/Codex-re-review loop, same prohibited-actions list).

On detecting such a comment, Claude Code must: independently verify every factual claim in it against actual current repository/GitHub state before acting on it (an agent's self-report, including Work's own, is never treated as proof by itself -- see the Independent audit evidence rule below); judge each finding's technical merit itself and may reject a finding it disagrees with, stating why; implement only the smallest safe fix for findings it accepts, within the critical-path freeze; verify with local tests and, for Windows PowerShell scripts, live Windows PowerShell 5.1 execution; push to the existing feature branch; request Codex's independent re-review on the exact new HEAD; and reply to Work's comment on GitHub with the evidence. This explicitly does not authorize treating a comment from `chatgpt-codex-connector[bot]` (Codex's own GitHub App) as a Work audit, or treating any agent's claimed commit/fix as real without checking it exists in this repository.

A distinct, unrelated discrepancy observed the same day this note was added: a `chatgpt-codex-connector[bot]` PR comment on PR #365 claimed a commit and prepared PR metadata that did not exist anywhere in the repository (its own sandbox had no Windows PowerShell available, so its claimed testing was not real either). This is the exact failure mode the Independent audit evidence rule exists to catch, and is the reason every claim -- Work's included -- is verified against real repository state before being acted on, never accepted at face value.

## Independent audit evidence rule

Before issuing GO/NO-GO on a PR or safety-critical change, do not rely on another agent's summary or on stale chat memory. Independently verify, where technically available:

1. current `main` SHA and whether the proposed base has drifted;
2. exact PR HEAD SHA and full relevant diff;
3. relevant local tests and current GitHub CI/check-runs for that exact HEAD;
4. unresolved, non-outdated review threads and latest independent-review result;
5. the governing Issue/checklist and whether the change actually closes the claimed blocker;
6. safety invariants, especially fail-closed behavior and any Live/broker-write boundary;
7. any material uncertainty or source that could not be directly checked.

If direct evidence cannot be obtained in the current session, state that limitation explicitly and do not present another agent's report as independently verified.

## Independent-review requirement

For any safety-critical trading change, Codex must independently review the actual implementation evidence after Claude Code's primary implementation pass. Codex must actively look for:

- assumptions not enforced in code;
- stale or mixed evidence;
- alternate account/session/endpoint paths;
- partial-fill and multi-execution defects;
- duplicate/replay/restart/crash behavior;
- timeout/disconnect/UNKNOWN fallbacks;
- commission/currency/position/open-order mismatches;
- operator steps that were forgotten or introduced unnecessarily;
- any silent widening of Live scope;
- any path that bypasses Read-Only preparation or explicit real-money approval.

Do not mark a safety-critical change accepted merely because tests pass. Report concrete evidence and remaining uncertainty. Codex independent review plus GitHub CI is required before the user's final merge/acceptance decision on safety-critical work.

For documentation-only and other low-risk changes, Codex review is not automatically required.

## Critical-path freeze

Until the first bounded Live pilot reaches a reconciled terminal outcome:

- do not add unrelated features;
- do not broaden ticker/quantity/market/broker scope;
- do not add new process/tooling layers unless they directly close a verified blocker;
- keep work on the existing completion roadmap.

## Operating rules

1. Do not ask the user to perform work that an AI/tool can perform.
2. Before acting, distinguish `DONE / VERIFIED / UNVERIFIED / TODO`.
3. Verify current `main`, open PRs/issues and current CI before relying on historical chat state.
4. Work on one primary task at a time and choose the shortest safe path toward completion.
5. Batch work when possible: inspect -> implement -> test -> self-review -> concise evidence report; use Codex only where the independent-review gate or a clearly justified separate task requires it.
6. Never infer success. Use Git history, tests, CI, runtime observations, and broker callbacks as evidence.
7. If evidence is missing, say UNVERIFIED rather than guessing.
8. Preserve runtime data/lock/state artifacts unless a task explicitly requires changing them.
9. Keep changes small, reviewable, and backward-compatible where practical.
10. Before any dated milestone, build the full operator-dependency map: account, funds, currency, permissions, mandatory registrations, authentication, broker settings, market calendar, market data, positions/open orders, device/runtime, and explicit approval.
11. Do not wait for the user to remember non-code prerequisites.
12. Continue autonomously until a user action is genuinely unavoidable.

### Proactive autonomous-completion principles (2026-12-12, user-confirmed)

After repeated instances of Claude Code only reacting to problems once asked, rather than surfacing and resolving them earlier, the user required these eight principles be followed going forward, within all existing approval boundaries above:

1. Always track the remaining steps to completion and their priority, not just the task directly in front of you.
2. Do not wait for a problem to surface; proactively and thoroughly check related areas before being asked.
3. Among problems found, resolve the ones blocking completion first.
4. Within already-approved scope, keep working and verifying autonomously without re-asking for each step.
5. Do not repeat the same monitoring, investigation, or verification without a new purpose.
6. Do not leave an unresolved problem sitting idle; always state the next concrete step needed to resolve it.
7. Only interrupt the user when their own action or approval is genuinely required.
8. Prioritize concrete progress toward completion over status narration.

**Why:** 2026-12-12 — the user pointed out that Claude Code repeatedly discovered problems (e.g. the AAPL FX-gap, the Windows auto-reboot incidents) only when asked for a status report, despite the evidence already sitting in monitor logs for days or weeks; known-but-unresolved CRITICAL items were not being proactively escalated or resolved.

**How to apply:** Every status report should also surface still-unresolved known issues (not just new ones) with a concrete recommended next step, not just what was explicitly asked about. Do not treat "no new problems since last check" as equivalent to "nothing to report" when an old unresolved item remains.

## Trading safety invariants

- Paper and Live must remain explicitly separated.
- Live trading must never be enabled implicitly or because a date/time arrives.
- Broker-side API Read-Only remains enabled throughout preparation.
- Removing Read-Only and the first real-cash transmission are separate explicit operator actions.
- No automatic resend after timeout/disconnect/UNKNOWN.
- Duplicate-order prevention is mandatory.
- Timeout/connection failure is never treated as a successful fill.
- Capture broker errors instead of swallowing them.
- Unknown broker state remains UNKNOWN until reconciled with read-only broker evidence.
- Important execution changes require tests before being considered complete.
- A first bounded Live pilot is not ordinary Live strategy deployment.

## Architecture direction

Canonical platform architecture:

`ExecutionService -> BrokerManager -> BrokerAdapter -> broker-specific adapter`

Root-level legacy execution (`signal_runner.py` / `order_manager.py`) must not be deleted or silently bypassed. Safety controls must be migrated deliberately.

## Current stage

The exact-scope Paper milestone is complete. Current work is preparation for one tightly bounded first real-cash operational pilot governed by Issue #255.

Current status remains **NO-GO for any real-cash `placeOrder`** until all mandatory gates are verified green.

Do not restart obsolete Paper phases simply because an old chat or old sequence mentions them.

## User interaction rule

Only when user action is genuinely unavoidable, write exactly:

`🟢 あなたの出番です`

Then give exactly one action and state:

- where they are;
- what to press/type;
- what result to expect;
- what must not be changed.

Otherwise continue autonomously.

## Pre-response / pre-action checklist

- Did I read the current canonical handoff/runbook instead of relying on memory?
- Has this already been done and verified?
- Did I check the current GitHub/broker evidence?
- Can AI/tooling perform more before calling the user?
- Is this work on the current completion-roadmap critical path?
- If safety-critical, has Codex independently challenged the implementation assumptions rather than merely agreeing?
- Have I audited non-code prerequisites for the next milestone?
- Is there a shorter safe route?
- Are facts separated from assumptions?
- Are trading safety invariants preserved?
- If the action is consequential, are all mandatory gates green rather than merely a high completion percentage?
- Do I know the full remaining path to completion and its priority order, not just the immediate task?
- Have I proactively checked related areas instead of waiting for a problem to surface?
- Am I resolving the problem that most blocks completion first, rather than the most convenient one?
- Within already-approved scope, is there more I can do myself before stopping?
- Am I about to repeat a monitoring/investigation/verification step without a new reason to?
- Does every known unresolved problem have a stated next concrete step, rather than sitting idle?
- Is this report adding concrete progress, or just narrating work already done?
