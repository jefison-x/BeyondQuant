# ADR-0142 — Recover settled research groups after service replacement

Status: Accepted (explicit maintainer authorization, 2026-12-25)

## Context

ADR-0134 denies replacement with multiple pending events. ADR-0141 admits
several exact data requests from one question. Losing an instance between
preparation and the final answer must not strand eligible requests or turn
a lost acknowledgement into a second execution.

## Decision

Amend only the single-event research exception in ADR-0134. At most eight
read-only continuations from one question may survive instance replacement.
Fence the old authority, require closed executions and acknowledged lifecycle
boundaries, then check owner, workspace, session, trace, message, source root,
scope and pinned data evidence for each eligible request. Retain the original
IDs, budget and single execution slot. Revalidate on claim and bind. A stop,
new question or revoked access prevents further automatic execution for the
affected request. Other pending work still blocks replacement.

Persist dispatch evidence independently of process memory. A matching receipt
proves acceptance only. Reconcile against the original execution and persisted
answer. Never dispatch a claimed or executed request again on ambiguity.
Report unresolved outcomes separately from work awaiting recovery.

Use expiring worker leases and generation checks. Resume verified segments
under the original request, fencing stale publishers. A provider read cut off
before a durable checkpoint can recur. This does not grant additional writes,
approvals, trading, cross-workspace access or a retry of unknown tool outcomes.

## Verification

Exercise real multi-turn conversations on an isolated stack with retained
volumes. Compare demand and continuation IDs, distinct roots, answer counts,
segment checkpoints and final history across failures. Cover negative authority,
version, cancellation, supersession and ambiguous receipt cases in tests.
