# Service API and single-host queue

## Deployment and ownership

Ekza Studio owns the customer session, checkout UI, and draft import. Its server-side checkout routes call the Avatar Pipeline service with a short-lived, audience-scoped assertion containing the account subject and the allowed operation. Use the existing server-side identity mechanism if it can carry a stable verified subject. A shared operator token identifies an operator and cannot represent individual customers. Keep the current Studio generation gateway for its existing providers. Add a dedicated paid-avatar checkout surface so the existing quote and artifact types retain their meaning. The FastAPI checkout and job IDs are canonical. Store them with the Studio draft.

Run three supervised processes on one host. FastAPI handles HTTP and input staging, a reconciliation process reads chain state, and a worker runs the avatar pipeline and Blender. A local SQLite database and a persistent, private filesystem back all three. FastAPI's in-process background hooks are suitable for lightweight request follow-up. Use a durable queue and worker claim for rendering. SQLite WAL requires a single host using a local filesystem. [FastAPI Background Tasks](https://fastapi.tiangolo.com/tutorial/background-tasks/#caveat) · [SQLite WAL](https://www.sqlite.org/wal.html)

Use the [Studio checkout assertion contract](../studio-checkout-contract.md) for the backend request and account identity. Studio integration should reuse the gateway's upload, progress, and artifact UX where possible. Its existing `ProviderAdapter.plan/submit/status/cancel` can later project already-admitted jobs into the generic generation UI. Checkout, settlement, full VRM bundles, and retries keep the richer contract below. `packages/gen-gateway/src/adapters/types.ts` and `packages/gen-core/src/types.ts` are the Studio integration points.

## HTTP contract

All resource routes use `/v1`. Verify the authenticated account before returning uploads, checkouts, proofs, jobs, and downloads. For cross-account IDs return `404`. Keep operator scopes separate from customer scopes. UI and API versions should stay independently deployable.

| Method and route | Contract |
| --- | --- |
| `GET /v1/catalog` | Return SKU revision, allowed classes and input modes, fiat reference price, active rails, limits, published terms when available, and the current `download_days` or `null`. An offline mainnet renderer sets `renderer_unavailable`. The recovery display uses `reconciliation_unavailable` for networks paused for payment verification and `deposits_unavailable` for EVM networks awaiting fresh receiving addresses. |
| `POST /v1/uploads` | Accept one raw image body into private storage. Limit to 5 MiB and cap pixel dimensions. Recognize PNG, JPEG, and WebP by signature and dimensions. Return an opaque `input_id`, SHA-256, content type, and byte count. |
| `POST /v1/checkouts` | Require `Idempotency-Key`. Validate the displayed fiat price, accepted terms and quoted download window, pin inputs, reserve capacity, obtain the payment destination or reference, and create one invoice with one to eight waiting jobs. Return `201` with invoice instructions and job IDs. |
| `GET /v1/checkouts` | Return the latest twenty checkouts belonging to the authenticated account. |
| `GET /v1/checkouts/{checkout_id}` | Return invoice state, verified payment progress when available, job summaries, price allocations, and support reference. |
| `POST /v1/checkouts/{checkout_id}/payment-proofs` | Accept a transaction ID or signature for the invoice's existing rail and return `202`. A client proof is a lookup hint. Deduplicate attempts and rate-limit lookups. |
| `GET /v1/jobs/{job_id}` | Return state, named stage, timestamps, retry classification, delivery expiry, and artifact metadata once ready. |
| `POST /v1/jobs/{job_id}/cancel` | Cancel an eligible unclaimed line and record refund eligibility in the same transaction. Return a state conflict when a worker has claimed it. |
| `GET /v1/jobs/{job_id}/artifacts/{artifact_id}` | Serve a private artifact to its owner with a fixed MIME type, download filename, and checksum. A known artifact beyond its download window returns `410 artifact_expired`. |
| `GET /healthz` and `GET /readyz` | Report process liveness and SQLite readiness. The operator command `controls renderer-health` reports worker presence and the active lease separately. |

Example checkout request for an unconfigured test pilot with `Idempotency-Key: demo-checkout-01`. Price, network destination, provider/model, pipeline revision, and Blender flags resolve on the server. When a terms document is published, include `terms_acceptance` with the accepted `revision` and `sha256` from the catalog. A mainnet catalog offers checkout after terms are published.

```json
{
  "sku": "rigged-avatar-v1",
  "rail": "solana-devnet",
  "lines": [
    {
      "input_id": "upl_example",
      "class": "warrior",
      "author": "Ekza Demo",
      "avatar_permission": "onlyAuthor",
      "commercial_usage": "personalNonProfit",
      "allow_redistribution": false
    }
  ]
}
```

Example `201` response with synthetic pricing and a placeholder test recipient.

```json
{
  "checkout_id": "chk_example",
  "invoice": {
    "id": "inv_example",
    "state": "open",
    "network_id": "solana-devnet",
    "asset": "SOL",
    "amount_atomic": "25000000",
    "decimals": 9,
    "recipient": "EXAMPLE_TEST_PUBLIC_KEY",
    "reference": "EXAMPLE_SOLANA_PAY_REFERENCE",
    "expires_at": "2026-12-03T12:15:00Z",
    "fiat_reference": {"currency": "USD", "minor_units": 250}
  },
  "jobs": [{"id": "job_example", "state": "awaiting_payment"}]
}
```

Artifact kinds are `blend`, `vrm`, `omoba_glb`, `turnaround`, `recipe`, `import_manifest`, and `validation_report`. A ready job lists each artifact's opaque ID, kind, byte count, filename, MIME type and SHA-256. Studio imports the VRM or GLB and can retrieve the editable source separately.

Alternatively a line includes a validated versioned `recipe` object in place of `input_id`, bounded to 32 KiB. Exactly one input is required. The service assigns recipe and output IDs. A repeated idempotency key with the same canonical request returns the original checkout, including its invoice and job IDs. A different request with the same key returns `409 idempotency_conflict`. Concurrent requests with the same key acquire one reservation and one payment destination. Use `429` with `Retry-After` for per-account limits, `503` for paused capacity or price feeds, `413` for excessive bytes, and `422` for an invalid input. Error bodies include a stable code and a correlation ID.

The current terms document and the invoice are checked in the same transaction. A fresh order submitted with an older revision returns `409 terms_changed` before receiving a payment destination. A successful order keeps the text, digest, and time of acceptance linked to that invoice. The owner can read the archived version in order details. Retrying the same request returns the existing invoice even after the active terms change.

When the catalog gives a finite `download_days`, include that value in checkout. A request for a fresh invoice with a stale window returns `409 delivery_window_changed`. The accepted duration is immutable on the invoice. A published job's `delivery` includes ISO 8601 UTC `ready_at`, nullable `expires_at`, and `expired`. The API stops serving downloads at the deadline and preserves the job in the order. A private Registry draft saved before the cutoff has its own file. Operators can preview and remove expired published files. See the [retention walkthrough](../local-paid-pilot.md#manage-download-windows).

Polling is the first-release progress transport. Return `updated_at` and a version or ETag so Studio can resume and back off. Add SSE only when polling traffic or UX justifies it. Checkout summaries and job details can report `stage` for a running job with a current lease. The worker records `generating_recipe` for a new vision request, `rendering` when launching Blender, and `validating` when the verifier or final publication checks start. A saved recipe starts at rendering. The separate `state` field remains authoritative for queue membership, cancellation, and delivery. Queued lines can include `delivery_estimate` with estimated seconds to publication when recent renderer measurements and scheduling state support it. See the [delivery report](../local-paid-pilot.md#measure-delivery-times).

## State and storage

- Jobs use `awaiting_payment → queued → running → verifying → succeeded`. Failure branches include `retry_wait`, `needs_attention` and `failed`. Eligible lines can become `canceled`. Expiry releases unpaid reservations after the reconciliation grace interval. Expired views remain recoverable when a timely finalized payment is later discovered.
- Persist separate invoice and refund states, the immutable checkout lines, payment observations, settlements, entitlements, worker attempts, validated recipe checkpoints, artifact manifests, and an append-only audit log. The payment specification owns eligibility. Each line has one entitlement at most, and each entitlement identifies exactly one job.
- Use SQLite WAL with `synchronous=FULL`, foreign keys, short transactions and a bounded busy timeout. Store inputs, private attempt files, verified outputs, and backups under an operator-configured data root. Plan a migration before adding workers on other hosts.
- Back up SQLite and its referenced private files together. Verify the bundle before restoring it into a new data directory. Keep checkout and worker claims paused while treasury and prior attempts are reconciled. Restored invoices retain their assigned receiving addresses. Retire EVM addresses that were free in the snapshot and use a fresh pool for new invoices. See the [restore walkthrough](../local-paid-pilot.md#back-up-and-restore-paid-orders).
- Initial configurable limits are one Blender slot, eight lines per checkout, sixteen active lines per account, and sixty-four active lines globally including unpaid reservations. Check free disk, outstanding reservations and spend limits before issuing a payable checkout. Schedule FIFO within each account and rotate among accounts with eligible work. A batch occupies normal per-line capacity; a paid retry retains its existing slot until terminal.
- A payment finalized after a restart or capacity pause still releases the order's entitlement. If recovery would exceed a cap, pause new checkouts and let existing jobs drain. A capacity limit never discards verified settlements.
- Gate fresh mainnet invoices on a renderer heartbeat observed within 20 seconds and on its current claim lease. Check the gate in the transaction that assigns the payment destination. Return `503 renderer_unavailable` for a stale renderer on an otherwise available rail. Payment reconciliation and valid invoice replays remain available during the outage.
- Gate fresh mainnet invoices on a completed reconciliation pass within 60 seconds for the current provider list of the selected network. The same transaction returns `503 reconciler_unavailable` when that pass is missing or stale. Continue accepting transaction references and replaying valid existing invoices.
- Reserve an estimate of workspace for each admitted line above a free-space floor on the data filesystem. The renderer checks space for one job independently so funded work can drain while new invoices are paused. See [storage controls](../local-paid-pilot.md#manage-data-volume-capacity).
- Persist independent operator controls for checkout and new renderer claims. Admit sketch orders against the current day's estimated inference capacity after accounting for accepted work. At dispatch, reserve the configured cost per sketch in an immutable job-linked record. Sketch work can wait for a new UTC day without consuming a render attempt. Saved recipes remain eligible when the inference budget is exhausted. See the [operator controls](../local-paid-pilot.md#control-checkout-rendering-and-inference-cost).

## Worker execution and recovery

1. In one write transaction claim an eligible row with a lease owner, a monotonically increasing fencing token, an attempt number, and a deadline. A heartbeat extends the lease. Each update, checkpoint, or publication must match the current token. Claim and cancellation are mutually exclusive.
2. Freeze and record input digest, provider/model, rates and cost budget, rig/builder/verifier digests, and output profile revision. Obtain a recipe only when the persisted valid checkpoint is absent. Save the valid recipe durably before starting Blender. If the provider's answer may have been charged and the call outcome is unknown, move to attention unless the provider can reconcile the request or guarantees idempotent retry.
   Capture any available provider request IDs and token counts before validating the recipe. Import the receipt into the existing immutable inference dispatch and retain the reservation independently of the observed usage. Keep the operator's report private. See the [usage reconciliation walkthrough](../local-paid-pilot.md#reconcile-provider-usage).
3. Reuse the existing harness as a subprocess with fixed server-controlled arguments and a fresh attempt directory. Rebuild from the saved recipe. Run Blender and verification in an isolated worker account with resource limits and no inherited wallet or provider credentials. Use the existing 600-second Blender and 90-second validator guardrails as initial defaults. Terminate the process group on timeout. Recover a stale claim only after its prior child is stopped or otherwise fenced from consuming the same local render slot.
4. Validate required names, formats and SHA-256 from the completed attempt. Publish an immutable attempt directory on the same filesystem with a durable rename. In a short transaction publish the complete manifest and mark the job successful only if the token still matches. A crash between file publication and database commit leaves an orphan for reconciliation. Downloads use the database's published manifest.
5. Retry known transient local failures from the saved recipe with bounded backoff and a capped budget. Separate invalid input, provider failure, render failure, storage exhaustion and lost lease in diagnostics. On final failure show a support reference and surface the existing entitlement for review.

Do not accept shell commands, local paths, remote model URLs, Blender Python, provider URLs or secrets as job inputs. Limit egress to configured providers and RPC endpoints by process role. Keep raw logs and receipts private, exclude tokens from logs, set retention per artifact class, and verify restore of database plus artifacts. After restoring an older snapshot, reconcile settlements and prior attempts before restoring checkout and worker claims.

## Acceptance cases

- Two Studio sessions replay one request while a worker and reconciler restart. The original checkout and jobs remain visible to the owner with no duplicate entitlement.
- Two workers race to claim one job. One token wins. Kill the winner before recipe persistence, after recipe persistence, and after publishing files but before committing the manifest. Retried Blender uses the saved recipe and the former token cannot publish.
- An eight-line batch blocks at the documented admission limit and then drains one render at a time. A second account obtains a fair turn. An account cannot open another user's upload, job, or artifact, even by known content hash.
- Out-of-disk and render timeout produce typed errors. Verified output is imported into Studio as a draft, and the OMOBA profile passes format, movement, and Combat Test smoke checks outside the paid request path.
