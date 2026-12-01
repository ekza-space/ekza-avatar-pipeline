# Studio checkout authentication and ownership

The checkout service consumes a verified Studio account UUID. The Studio backend first resolves its authenticated account through its existing session machinery, such as Ekza Registry's `GET /v1/studio/session` for a Registry-backed session. It uses the returned `user.id` after successful verification. Then it signs a dedicated request assertion for the Avatar Pipeline. The Studio server's `/api/avatar/*` gateway accepts a Registry session bearer and calls FastAPI with the signed assertion. Ekza Hub's `/api/studio/avatar/*` routes use the existing HttpOnly session and its refresh flow. The Hub server forwards the Registry bearer to the Studio gateway over the configured server connection. The rendering worker receives queued jobs through SQLite.

## Server-to-server request

Use TLS in deployment and restrict the Avatar Pipeline's inbound access to the Studio backend. Provision a dedicated random key of at least 32 bytes. Both servers share the key for this integration. The operator assigns a key ID and can keep the previous key available while rolling the signer over. Keep test and release key sets separate.

Use the compact JWS form with an `HS256` signature over the ASCII bytes of the two base64url segments, joined by a period. Omit base64url padding. Only the following protected header fields are accepted. [JWS serialization](https://www.rfc-editor.org/rfc/rfc7515) · [JWT best practices](https://www.rfc-editor.org/rfc/rfc8725)

```json
{"alg":"HS256","typ":"ekza-avatar-request+jwt","kid":"example-active-key"}
```

The required payload contains the authenticated account UUID, dedicated issuer and audience, a lifetime of up to 60 seconds, and the exact HTTP request. This example signs an empty GET body.

```json
{
  "iss":"ekza-studio",
  "aud":"ekza-avatar-pipeline",
  "sub":"62acebee-f2e1-43d0-b7dc-95c2b4003735",
  "iat":1796101200,
  "exp":1796101245,
  "method":"GET",
  "target":"/v1/checkouts",
  "body_sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "idempotency_key":null
}
```

Pass the assertion as `Authorization: Bearer <assertion>`. Sign the exact target path sent to the worker, with the `/v1/` prefix and without query parameters for these routes. Compute `body_sha256` over the exact transmitted bytes. Send a sketch as the raw image body with `Content-Type: image/png`, `image/jpeg`, `image/webp`, or `application/octet-stream`. Copy a checkout's `Idempotency-Key` into the assertion. Keep assertion and signing data out of logs. Requests to different paths, with changed bodies, or with a different idempotency key require their own assertion.

## Application entry points

`StudioAssertions.authenticate()` verifies the request and returns a `StudioPrincipal`. Pass this principal into `CheckoutService`; user-provided account IDs and prices are outside its input contract. `CheckoutError` exposes the HTTP status and a stable error code for the web adapter.

| HTTP route | Application method |
| --- | --- |
| `GET /v1/catalog` | `catalog()` |
| `POST /v1/uploads` | `upload(principal, file_stream)` |
| `POST /v1/checkouts` | `create(principal, idempotency_key, body)` |
| `GET /v1/checkouts` | `list_checkouts(principal)` returns the latest twenty orders for this account. |
| `GET /v1/checkouts/{id}` | `checkout(principal, id)` |
| `POST /v1/checkouts/{id}/payment-proofs` | `proof(principal, id, body)` |
| `GET /v1/jobs/{id}` | `job(principal, id)` |
| `GET /v1/jobs/{id}/artifacts/{artifact_id}` | `artifact(principal, id, artifact_id)` |
| `POST /v1/jobs/{id}/cancel` | `cancel(principal, id)` |

FastAPI caps sketch bodies at 5 MiB, checkout JSON at 288 KiB, and payment-proof JSON at 1 KiB. GET and cancellation requests use empty bodies. For artifacts, return a private response from the open `ArtifactDownload.stream` and close it on completion or disconnect. Set a fixed content type, safe filename, length, and `Cache-Control: private, no-store`. Job status exposes artifact IDs and digests. Filesystem references stay in the server's storage record.

The catalog lists supported sketch outfits in `sketch_outfits`. To fix the outfit for a sketch line, include `outfit` with one of those values in the signed checkout body. The supported options are `plate` and `cape`. Omit the field for automatic selection. A saved recipe supplies its own detail profile. Checkout responses include any explicit selection in `jobs[].outfit`.

The catalog includes `minimum_lines` with each offered network. It is the smallest batch size that meets the current native payment minimum. Checkouts below that minimum return `422 payment_below_minimum`. Studio refreshes the catalog after this response so the user can adjust the batch or pick another network.

Studio sends the selected rail's `price_quote` from the catalog in `POST /v1/checkouts`. This opaque token binds the fiat price per character, currency, precision and price revision on the selected network. A changed price returns `409 price_changed` before the service reserves an invoice or address. Refresh the catalog and let the customer review the new price. The exchange rate is applied when the invoice is created, and the customer sees the locked native amount before paying. Older clients can omit the token. Retries of issued invoices reuse the original token and body.

A retry of an issued checkout can recover the original invoice during a payment rail pause. A transaction ID submitted by Studio enters verification. It cannot grant the user a paid job. Use the payment reconciler for settlement.

## Studio gateway contract

Use the same method and the route suffix from the table above, replacing `/v1` with `/api/avatar`. Pass the signed-in user's Registry access token in `Authorization: Bearer ...` from the server handling the user's session. Use `application/json` for checkout and proof requests. The route returns `201` for uploaded sketches and created or replayed checkouts, `202` for submitted payment hints, and `204` for a canceled job. The artifact response includes `Content-Disposition` and `X-Artifact-Sha256`.

The proxy keeps a stable `error.code` and propagates the API's `X-Request-ID` when present. A response of `503` with `rail_unavailable` means the payment rail has paused new orders. A checkout retry uses the original idempotency key and the same request data.

## Hub browser contract

Use the same method and replace `/v1` with `/api/studio/avatar`. Send requests from the Hub origin with the existing Studio session cookie. Hub writes require the matching browser origin. For order creation, pass an `Idempotency-Key` and retain it if the outcome is uncertain. Send a raw sketch as the request body. Job cancellation has an empty body. Open an artifact URL from the Hub session to stream a private attachment.

Set `EKZA_STUDIO_AVATAR_GATEWAY_ORIGIN` on Hub to the operator-controlled Next.js server origin. The Hub route is disabled until that destination is configured. Keep the same account session across checkout creation, status polling, proof submission, and downloads.

## Refunds on order lines

A refundable job includes an optional `refund` object in checkout and job reads. `status` is `review`, `approved`, `submitted`, `needs_review`, or `confirmed`. `amount_atomic` is the locked allocation of that job in the invoice's native asset and decimals. `reason` is `canceled_before_claim` or `service_failure`. Confirmed refunds also expose `transaction_id` and `confirmed_at` (Unix seconds). The holder of the order can read its refund. Treasury approval and proof submission use the local operator CLI.

## Import a generated VRM into Studio

The job response includes `checkout_id`, the canonical ID of the order that owns the job. Submit an empty-body `POST /api/studio/assets/generated/{job_id}` using the Hub session to save a ready VRM. The reply contains `avatarId`. Registry fetches the job and private VRM through the same Studio gateway and validates the file before storing it. This route requires Registry's `EKZA_STUDIO_AVATAR_GATEWAY_ORIGIN` and the generated-avatar import migration.

The owner can repeat an interrupted request to recover the same draft. Registry records the job ID, checkout ID, source digest, asset, and initial revision. A different source uploaded by the owner while an import was pending is preserved. A saved model remains a private draft until the owner submits it through the normal Studio workflow.
