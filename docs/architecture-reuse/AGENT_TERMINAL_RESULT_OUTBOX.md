# Agent Terminal Result Delivery: Outbox + Inbox

Status: implementation design for `feat/agent-terminal-result-outbox-20261221`.
Phase 1 (executor-side local outbox, ACK handler, reconnect replay) is implemented; see
`docs/reports/AGENT_TERMINAL_RESULT_OUTBOX_PHASE1.md`.
Phase 2 (cloud durable receipts `agent_result_receipts`, `agent.result_ack` sender, broker settlement
after commit, restart recovery via TaskReconciler, run→device assignment) is implemented on branch
`feat/agent-terminal-result-inbox-20261221`; see `docs/reports/AGENT_TERMINAL_RESULT_INBOX_PHASE2.md`.
Phase 3 (recovered terminal results continue through the same retry policy as live dispatch, with durable
retry intents `agent_retry_intents`) is implemented on branch `feat/recovered-terminal-result-retry-20261222`;
see `docs/reports/RECOVERED_AGENT_RETRY_PHASE3.md`.

## Problem

The executor currently persists Agent log/progress events in its local SQLite spool before sending them. Terminal `agent.completed` and `agent.failed` messages are sent directly over the WebSocket. If the Agent finishes while the connection is unavailable, or the connection drops after the send but before the cloud has durably accepted the result, the executor can lose the only copy of the terminal payload.

A terminal result is more important than a progress event: losing it can leave a subtask running until recovery, and naïve retry can start duplicate work.

## Reuse rather than rebuild

- Reuse the existing `AgentLogSpool` SQLite file selection, WAL mode, busy timeout, reconnect lifecycle, and ACK-after-durable-write convention.
- Reuse the existing `ExecutionLog.source_event_id` unique key and `EventStore.record_audit()` path as the cloud-side durable inbox/deduplication primitive where suitable.
- Reuse `AgentRunBroker` for live in-process completion and its device-origin validation.
- Follow the Transactional Outbox / Inbox guidance: persist before send; allow at-least-once delivery; deduplicate by stable event ID; ACK only after durable acceptance. Do not claim network-level exactly-once delivery.

## Protocol contract

Terminal result payloads carry:
- `result_id`: stable UUID generated once on the executor and retained across every retry/reconnect.
- `run_id`: the logical Agent run identifier.
- The existing strict `AgentCompletedPayload` or `AgentFailedPayload` fields.

Add `agent.result_ack` with a strict `result_id` payload. A result row is deleted from the executor outbox only after this ACK is received.

Do not reuse `log_id` or `agent.log_ack`: terminal results have different lifecycle and recovery semantics.

## Executor outbox lifecycle

1. Agent execution returns a completed/failed result.
2. Serialize the exact terminal message and insert it into SQLite in one committed transaction before attempting WebSocket send.
3. Send the stored payload, preserving `result_id` on every retry.
4. Mark it sent with a timestamp only after the WebSocket send call succeeds.
5. On reconnect, reset in-flight markers and replay unacknowledged terminal results before/alongside log replay.
6. On `agent.result_ack`, delete only the matching result row.
7. If ACK is lost, resend the same payload and same ID. Never create a new ID for a retry.

The outbox must survive process restart and share the configured executor idempotency database path. It must not depend on an in-memory Agent adapter or run registry to recover payloads.

## Cloud inbox and settlement

1. Validate the strict terminal payload and authenticated connection device identity.
2. Persist a durable receipt keyed by `result_id` with the full serialized payload, run/task/device identity, and received time. The uniqueness constraint is the deduplication boundary.
3. Only after the receipt transaction commits may the cloud send `agent.result_ack`.
4. Settle the live `AgentRunBroker` only after the durable receipt is committed.
5. Duplicate delivery of the same `result_id` must not create another receipt or repeat business state transitions.
6. A result from a different device than the device assigned to the run must be rejected, not ACKed as accepted.
7. If the broker no longer has an in-memory waiter (cloud restart), retain the durable receipt for deterministic recovery. Recovery must consume the receipt and update AgentRun/Subtask through the same business transition path used by live dispatch; do not mark a task successful merely because a receipt exists.

The cloud ACK means “the cloud durably owns this result and can recover it,” not “the task has passed verification.”

## Crash-window matrix

| Failure point | Required behavior |
|---|---|
| Executor crashes before local insert | No terminal result exists; this is an execution-recovery problem and must not be disguised as delivery success. |
| Executor crashes after local insert, before send | Replay the same result after restart. |
| WebSocket send fails | Keep the row; retry later. |
| Cloud receives message but crashes before durable commit | No ACK; executor retries. |
| Cloud commits receipt but crashes before ACK | Executor retries; unique result ID deduplicates; cloud sends ACK again. |
| Cloud sends ACK but executor crashes before deleting row | Executor retries; cloud deduplicates and ACKs again. |
| Duplicate reaches live broker | Durable receipt prevents repeated settlement; broker's one-shot Future remains authoritative for the live waiter. |
| Cloud restarted and broker waiter is absent | Persist receipt and recover via the durable receipt reconciliation path; do not silently discard it. |
| Result says timeout/cancelled and process stop is unknown | Preserve existing `stopped` / `cancel_confirmed` semantics; never allow a retry unless process termination is confirmed. |

## Ordering and idempotency

- A single run has one terminal result. The cloud must reject a second, conflicting terminal result ID or payload for the same run rather than silently overwriting the first.
- Retries of the same result reuse the same `result_id`.
- Preserve log ordering where possible, but terminal correctness must not depend on all progress logs arriving first.
- Keep the result receipt until the business state transition/recovery is complete and the configured audit retention policy permits cleanup.
- Do not purge unprocessed terminal receipts with ordinary execution-log cleanup.

## Observability

Expose at least:
- pending terminal result count on the executor;
- age of the oldest pending result;
- result delivery attempts / send failures;
- cloud receipt duplicate count;
- cloud receipts awaiting business reconciliation;
- reconciliation failures with `result_id`, `run_id`, `task_id`, and `device_id`.

Logs must not include credentials or full sensitive environment data.

## Required tests before merge

### Local SQLite outbox
- insert/read/mark-sent/ACK/delete;
- process restart using the same SQLite path;
- ACK loss and repeated delivery preserve the same ID and payload;
- concurrent append and ACK operations;
- malformed or unknown ACK does not delete another row;
- WAL/SQLite busy retry behavior.

### Cloud inbox
- first result creates one durable receipt;
- same ID + same payload is idempotent and ACKed again;
- same ID + conflicting payload is rejected;
- same run + conflicting terminal result is rejected;
- receipt commit failure sends no ACK and does not settle broker;
- wrong device is rejected;
- receipt is recoverable when broker has no in-memory waiter;
- recovery updates AgentRun/Subtask once, through existing state transition/business logic.

### End-to-end fault injection
- disconnect before terminal send;
- disconnect immediately after send;
- cloud commit followed by dropped ACK;
- executor restart with pending result;
- cloud restart after receipt commit but before business settlement;
- duplicate result delivery;
- cancellation/timeout with `stopped=false` remains non-retryable.

## Non-goals

- No exactly-once transport claim.
- No change to Agent process cancellation, process-tree verification, or retry policy.
- No automatic merge to `main`.
- No deletion of result receipts before recovery and audit requirements are satisfied.

## Phase 3: recovered result retry (durable retry intent)

Problem: after a cloud restart, `reconcile_receipt` applied recovered terminal results through
`finish_run` + `_finalize_subtask` but never re-entered the live retry loop, so a retryable TIMEOUT or
transport FAILED recovered after restart had different business behavior from the same failure in a live run.

Design (same rules, persisted decision):

1. `dispatcher.settle_recovered_result` runs `finish_run` first (as before), then evaluates the same
   `_should_retry(result, attempt)` semantics plus task state gates (task `running`, subtask `running`).
   Only if retry is allowed, `RetryIntentService.decide` decrements the task-level retry budget and writes
   one `agent_retry_intents` row (status `pending`) **in the same transaction** — so a crash cannot spend
   budget without a decision, and a duplicate reconciliation cannot decide twice (`result_id` is unique).
   The subtask is **not** finalized when a retry is decided.
2. The intent stores the planned attempt, previous agent, failure reason, backoff window (`not_before`,
   from `retry_backoff_base_seconds` / `retry_backoff_max_seconds`), whether switching agents is allowed
   (only when the recovered result has no artifacts) and the remaining budget for audit.
3. `TaskReconciler.run_once` keeps its order: receipts → reap orphan intents → requeue stale tasks.
   `requeue_interrupted` returns interrupted `launched` intents to `pending` (their run was closed as
   failed), then `dispatch_orchestrated` claims the task again. `_launch_subtask` sees the pending intent
   and calls `_launch_retry_intent`: same agent selection rules (`pick_agent(exclude=previous)` when no
   artifacts, same agent when artifacts exist), `claim_slot`/`release_slot`, `build_adapter`, backoff
   window wait, then `start_run` with `attempt = max(next_attempt, planned_attempt)`
   (`agent_runs.idempotency_key` still arbitrates uniqueness) and a conditional `pending → launched` update.
4. No available agent / slot / adapter build failure / backoff window keeps the intent `pending` and the
   receipt unreconciled; the orchestration loop stops without finalizing or aggregating and the reconciler
   retries after the lease expires. Cancellation, task terminal states and other-path finalization abort
   pending intents (`aborted`) and write the reason into `reconcile_error`.
5. Audit: recovery retries log through the existing `_record_retry` path (`execution_logs` kind `agent_run`
   + `subtask_retry` event) and include source run, new run, `result_id`, old/new agent, attempt, failure
   reason, switched flag, backoff seconds and remaining retry budget.

Invariants kept: no state-machine bypass; no retry for cancelled / `cancel_confirmed=false` / business
FAILED / exceeded attempts / exhausted budget; task-level budget shared with live retries; at-least-once
result delivery plus stable `result_id` and `(subtask, attempt)` idempotency keys; receipts stay
unreconciled while the decision is not yet launched.
