# Local paid-job pilot

Run the FastAPI checkout, payment verifier, and Blender worker on the same host. The CLI exposes Sepolia, Solana Devnet, and BSC Testnet. Store the SQLite file, private uploads, job workspaces, and output artifacts in a dedicated data directory accessible to the local operator only.

The pilot accepts a saved recipe or a staged image. It uses one Blender slot. Blender and OMOBA validation use the existing repository tools. For a sketch, configure the provider and model on the worker and supply only that provider's existing API key in its environment.

## Configure a test rail

Create an operator configuration outside source control. The following Sepolia example uses placeholder values and synthetic pricing.

```json
{
  "ethereum-sepolia": {
    "rpc_url": "https://rpc.example.invalid/sepolia",
    "unit_atomic": 1000000000000000,
    "currency": "USD",
    "unit_minor": 250,
    "revision": "test-price-1",
    "quote_valid_until": 0
  }
}
```

Set `quote_valid_until` to a Unix timestamp that covers the invoice's fifteen-minute inclusion window. For FX pricing, replace `unit_atomic` with a `rate` object that contains `source`, `fiat_per_coin` as a decimal string, `observed_at` as a Unix timestamp, and optionally `fiat_decimals` (defaults to 2). A snapshot remains eligible for a new order for three minutes. The service prices the whole batch once, locks the amount, and stores the snapshot with the invoice. Use `bsc-testnet` for BNB and `solana-devnet` for SOL. A Solana entry also takes a public base58 `recipient`. The reconciliation process checks the endpoint's chain identity against the testnet profile, including the pinned Solana Devnet genesis hash. EVM rails draw a different receiving address for each invoice from a merchant-managed JSON array of public addresses.

### Check receiving address inventory

```bash
python -m avatar_service --data runs/pilot controls deposits
```

The command shows the number of unassigned receiving addresses for each EVM rail in the chosen environment. When a pool runs out, Studio pauses new invoices for that network and continues serving existing orders. Import fresh public addresses using `import-deposits` before reopening sales. A batch uses one address for its invoice.

### Set a minimum payment per network

Set `minimum_atomic` on a rail to require a minimum native amount for the whole batch. Use a positive integer in the native asset's smallest unit. The service checks the exact rounded batch price and shows the required number of characters in Studio. A rail is omitted from the catalog while the largest supported batch is below its minimum. Leaving the setting out lets a single valid character use the rail. Apply the minimum to new checkouts by updating the rail configuration. Existing invoices keep their original amounts.

### Check RPC readiness before opening an invoice

Run a one-shot check against the pilot configuration and an isolated pilot data directory.

```sh
python -m avatar_service --data runs/pilot --environment pilot \
  rail-health --config /path/to/test-rails.json --once
```

The command reports readiness for each configured rail and exits with status 1 if any rail is unavailable or the configuration has no rails. It checks the pinned chain or cluster identity and the age of the finalized block. The freshness limit is 30 minutes for Sepolia and two minutes for BSC Testnet and Solana Devnet. Configured RPC fallbacks are tried when the initial endpoint is unavailable or returns a stale finalized head. Pilot checkout availability is independent of this diagnostic. Use the separate two-character wallet rehearsal to check real settlement.

## Enable live market prices

Set `"rate_feed": "coingecko"` instead of `unit_atomic` or an inline `rate` on each network that should use market pricing. Keep `currency`, `unit_minor`, and `revision` as merchant settings. Set `fiat_decimals` for a currency whose minor unit uses a precision other than two. For example, the pricing fields for a live USD offer are `"rate_feed": "coingecko"`, `"currency": "USD"`, `"unit_minor": 250`, and `"revision": "retail-usd-1"`. An optional `quote_valid_until` caps the availability of new quotes.

Run the refresher against the same SQLite data directory as the API. The first command performs a one-shot check. Run the second as a separate process to refresh every minute.

```sh
python -m avatar_service --data runs/pilot rates --config /path/to/test-rails.json --once
python -m avatar_service --data runs/pilot rates --config /path/to/test-rails.json
```

The refresher reads the provider's market timestamp for ETH, SOL, and BNB in one request. It saves only fresh observations and preserves the last newer observation during partial failures. The API reads the snapshots from SQLite and pauses new orders for an affected rail once its quote is older than three minutes. Already issued invoices retain their exact native amounts, original rate snapshots, and payment eligibility. Keep the rail's RPC configured so existing payments can still be reconciled. The rates come from market assets and serve as references for the corresponding testnet currencies.

For sustained refreshes, configure `AVATAR_COINGECKO_DEMO_KEY` or `AVATAR_COINGECKO_PRO_KEY` in the refresher's environment when you have access to the corresponding plan. The client sends the key in a request header to the plan's CoinGecko host. Enable the poll interval according to the account's quota. [Demo endpoint](https://docs.coingecko.com/demo/reference/simple-price) · [Pro endpoint](https://docs.coingecko.com/reference/simple-price)

## Run the checkout API and Studio proxy

Use Python 3.10 or later for the API environment. The standalone build CLI and worker retain their existing requirements.

```sh
python3 -m venv /path/to/avatar-api-venv
. /path/to/avatar-api-venv/bin/activate
python -m pip install -r requirements-service.txt
python -m avatar_service --data runs/pilot api --config /path/to/test-rails.json
```

Set `AVATAR_STUDIO_ASSERTION_KEYS` on the API process to a JSON object mapping key IDs to dedicated, unpadded base64url secrets of at least 32 bytes. The API binds to `127.0.0.1:8790` by default. Use TLS and private ingress between hosts. `/healthz` reports liveness and `/readyz` checks the SQLite store. The signed catalog lists rails eligible for new quotes. Replace operator configuration files atomically so checkouts see a complete revision. The market-rate refresher maintains its snapshots in SQLite. An unreadable pricing configuration pauses new quotes and existing orders remain accessible.

Run Ekza Studio as a Next.js server and configure these server-side variables. The key must match the corresponding entry in the API key map. Keep these values out of `NEXT_PUBLIC_*` and source control.

| Studio variable | Purpose |
| --- | --- |
| `AVATAR_CHECKOUT_ENABLED=1` | Enable the same-origin `/api/avatar/*` routes. |
| `AVATAR_STUDIO_REGISTRY_ORIGIN` | Ekza Registry origin used to verify the existing Studio session. |
| `AVATAR_PIPELINE_ORIGIN` | Avatar Pipeline origin. Omit the `/v1` suffix. |
| `AVATAR_STUDIO_ASSERTION_KEY_ID` | Active request-signing key ID. |
| `AVATAR_STUDIO_ASSERTION_KEY` | Active unpadded base64url request-signing secret. |

The Studio gateway replaces the `/api/avatar` prefix with `/v1` and signs the exact request. It sends the customer's Registry bearer only to Registry. Set `EKZA_STUDIO_AVATAR_GATEWAY_ORIGIN` on the Hub server to the Studio Next.js origin. The Studio catalog then links to `/studio/generate`. From that page, a signed-in user can create a batch, open or recover its invoice, submit a payment proof, and resume private downloads from My orders. The [checkout contract](studio-checkout-contract.md) describes the routes and input formats, including sending a sketch as a raw PNG, JPEG, or WebP. The static Studio build omits the server route.

To enable **Save as private draft** on ready characters, set the same `EKZA_STUDIO_AVATAR_GATEWAY_ORIGIN` on the Registry API and apply its generated-avatar import migration. The Registry downloads the verified VRM with the owner's session, checks its size and SHA-256, and creates one draft per generation job. Repeated imports open the same asset under **My uploads**. The existing submission and game-approval steps remain explicit user actions.

Run the worker and reconciler in separate processes against the API's data directory. Use the same test-rail configuration for the API and reconciler.

```sh
python -m avatar_service --data runs/pilot reconcile --config /path/to/test-rails.json
python -m avatar_service --data runs/pilot worker
```

For an installed Ollama vision model, run the worker on the same host as Ollama. The optional flag requests the JSON Schema response format via the compatible API.

```sh
python -m avatar_service --data runs/pilot worker \
  --provider compatible --model gemma3:12b \
  --compatible-url http://127.0.0.1:11434/v1 --compatible-structured-output
```

## Make a checkout from the operator CLI

Prepare a JSON array of lines. Each line has `class`, `author` and `recipe` (a version-1 recipe object), or `class`, `author` and `input_id` returned by the upload command. Sketch lines also accept a short `brief`. The authoring and usage flags described in the main README carry over into the render.

```sh
python3 -m avatar_service --data runs/pilot import-deposits \
  --network ethereum-sepolia --addresses /path/to/public-deposit-addresses.json

python3 -m avatar_service --data runs/pilot checkout \
  --network ethereum-sepolia --config /path/to/test-rails.json \
  --owner pilot-user --key test-order-0001 --lines /path/to/lines.json
```

Compare the returned network, recipient and native amount against the test wallet before sending a testnet transfer. Then submit the transaction ID, poll the verifier, and run the worker against the same directory.

```sh
python3 -m avatar_service --data runs/pilot proof \
  --owner pilot-user --invoice "$INVOICE_ID" --tx-id "$TESTNET_TX"
python3 -m avatar_service --data runs/pilot reconcile --config /path/to/test-rails.json --once
python3 -m avatar_service --data runs/pilot worker --once
python3 -m avatar_service --data runs/pilot job-status --owner pilot-user --id "$JOB_ID"
```

Omit `--once` to keep the reconciler or worker running. A payment must be independently verified before a job can run. A stale worker claim goes to operator review. After checking the logged failure and confirming the previous process has stopped, an operator can use `retry --id <job-id>` for a bounded rerun. The worker reuses a saved recipe and pauses on an uncertain provider call.

The SOL checkout also supplies a Solana Pay transfer URL containing the exact amount and invoice reference. Set the wallet to Devnet before opening the URL. The reconciler scans finalized reference history during the invoice window and the following grace period. A discovered signature still goes through full transfer verification. ETH and BNB use submitted transaction hashes. Manual submission remains available for SOL and for timely transfers discovered after the automatic scan window.

## Rehearse the three payment networks locally

From the pipeline repository, run the checkout rehearsal with Blender and the service dependencies installed. Choose a new output directory whose parent already exists. Pass the OMOBA runtime validator to include native import validation.

```sh
python -m tools.rehearse_paid_pilot \
  --output /tmp/avatar-pilot-rehearsal-01 \
  --blender /path/to/Blender \
  --runtime-validator /path/to/validate-runtime-vrm
```

The command starts a signed FastAPI service and local fixtures for Sepolia, BSC Testnet, and Solana Devnet. It rehearses two characters on each rail. The flow waits for simulated finality, checks that a repeated proof leaves the same two paid jobs, cancels and confirms a refund on one line, and renders the other in Blender. It checks every artifact download and checksum, verifies that another account gets a 404 on the VRM, and restores all three delivered bundles from a verified backup.

The output contains `report.json`, the isolated service data, and the backup and restored copies. Each case confirms the displayed price, accepted test terms, payment, refund, artifact checksums and render time. Restore verification reads the original price and terms along with the private files. This exercise uses synthetic RPC responses and payments. Use the testnet checkout workflow above for separate wallet, provider, and treasury rehearsals before commercial rollout.

For a local Studio import rehearsal, pass `--buyer <studio-account-uuid>` for an account in the isolated Registry test project. The fixture invoices then belong to that account. Follow Registry's generated avatar rehearsal to verify private import and repeat requests from its Studio session.

## Rehearse a paid order with a testnet wallet

Run this for each of `ethereum-sepolia`, `bsc-testnet`, and `solana-devnet`, with a fresh output directory per network. Use configured testnet RPCs that provide finalized history, a current test offer, and public receiving addresses controlled by the test operator. The buyer needs testnet funds and gas. The rehearsal exchanges signed requests with its own loopback FastAPI instance and uses the normal payment adapters and worker. The default rehearsal uses two saved recipes.

```sh
python -m tools.rehearse_testnet_order \
  --output /tmp/avatar-sepolia-wallet-01 --config /path/to/test-rails.json \
  prepare --network ethereum-sepolia --evm-recipient "$TESTNET_RECEIVING_ADDRESS"
```

For BSC Testnet, select `bsc-testnet` and its testnet receiving address. For Solana Devnet, omit `--evm-recipient`. The rail configuration supplies the public Solana recipient. To keep the resulting order under a disposable Studio account, pass its UUID with `--buyer`.

Confirm the invoice is open, the recipient is under test operator control, and the wallet is on the matching testnet. Send the exact `wallet_amount` within the invoice's inclusion window. For Solana, open `payment_url` with a Devnet wallet that keeps the reference in the transfer instruction. Sign and send in the wallet. A repeated `prepare` with the same options prints the same invoice and job IDs, so check the wallet's transaction history before retrying any send.

```sh
python -m tools.rehearse_testnet_order \
  --output /tmp/avatar-sepolia-wallet-01 --config /path/to/test-rails.json \
  complete --tx-id "$TESTNET_TX_HASH" \
  --blender /path/to/Blender --runtime-validator /path/to/validate-runtime-vrm
```

For Solana, omit `--tx-id` to exercise automatic reference discovery. The command returns 2 while settlement is pending or the invoice needs payment review. Run `complete` again with the same output directory to resume polling or verify completed deliveries. `--wait-seconds 0` performs one reconciliation pass. A completed report contains exactly one settlement, both original job IDs, and the download digests for two independently generated, native-validated VRM bundles. It also checks payment and checkout replay and verifies another account cannot download either VRM. Keep the private output for review. If any loopback RPC was configured, use its report only as rehearsal evidence for the software path.

### Rehearse two sketches using a vision model

Pass `--sketch-plan /path/to/sketches.json` with `prepare`. The file contains two entries. Image paths can be absolute or relative to the plan file.

```json
[
  {"class": "warrior", "image": "warrior-turnaround.png", "brief": "Keep the crimson hood and cloak."},
  {"class": "frostguard", "image": "frostguard-turnaround.png", "brief": "Keep the pale shoulder plates."}
]
```

The rehearsal snapshots both images inside its private output directory and uploads them through signed FastAPI requests. Repeating `prepare` resumes the same inputs. The worker calls the vision provider after settlement. For an installed Ollama model, add the following options to the regular `complete` command.

```sh
python -m tools.rehearse_testnet_order \
  --output /tmp/avatar-devnet-sketches-01 --config /path/to/test-rails.json \
  complete --blender /path/to/Blender --runtime-validator /path/to/validate-runtime-vrm \
  --provider compatible --model gemma3:12b \
  --compatible-url http://127.0.0.1:11434/v1 --compatible-structured-output
```

For an EVM invoice also supply its transaction hash. After a successful run, `report.json` binds each sketch SHA-256 and provider receipt summary to its delivered and independently validated VRM.

## Review and reconcile refunds

A canceled paid line enters refund review with its original allocation. A failed render enters review after exhausting retries. For an earlier failed attempt, the operator can choose to retry the job or open a refund review. Opening a review ends retries for that line. Other lines in the paid order continue independently.

```sh
python -m avatar_service --data runs/pilot refund list
python -m avatar_service --data runs/pilot refund status --job "$JOB_ID"
python -m avatar_service --data runs/pilot refund review --job "$JOB_ID"
python -m avatar_service --data runs/pilot refund approve \
  --job "$JOB_ID" --sender "$TREASURY_PUBLIC_ADDRESS" --recipient "$VERIFIED_REFUND_ADDRESS"
```

Confirm the customer's refund address through the merchant workflow before approving it, especially for payments from an exchange. Approval locks the sender, recipient, network, and full native allocation of that line. The CLI reports `amount` in atomic units and the asset's `decimals` for wallet display. The merchant treasury signs and sends one direct native transfer per line, with network fees paid separately. Transfer after approval and retain the outgoing hash or signature.

```sh
python -m avatar_service --data runs/pilot refund verify \
  --job "$JOB_ID" --config /path/to/test-rails.json --tx-id "$REFUND_TX"
```

The verifier checks the approved sender, destination, native amount, chain identity, and finality. A submitted reference stays pending when the transfer is unavailable or confirming. The reconciler checks pending refunds, using the same network configuration as payments. Reuse the same reference while it is pending. To correct a mistyped pending reference, pass `--replace "$INCORRECT_TX"` together with the correct `--tx-id`. The original stays active until the replacement independently verifies as a finalized transfer for the same approval. If a finalized reference fails verification, resolve the mismatch in the treasury workflow before submitting a replacement. A confirmed transaction can settle one refund or payment only. Studio displays the refund state, amount, and confirmed outgoing reference in My orders.

## Review transfers that did not settle an invoice

Studio shows the order reference, observed amount, and reason when a finalized direct transfer matches the invoice's receiving address and payment reference but arrives early or late, has a different amount, or follows an already settled payment. Each transfer is checked independently. Split payments stay in review, and a verified on-time transfer for the exact amount can still settle the order. Customers can submit a transaction reference from an expired order or report an extra transfer from a settled order.

```bash
python -m avatar_service --data runs/pilot payment-review list
python -m avatar_service --data runs/pilot payment-review status --invoice "$INVOICE_ID"
python -m avatar_service --data runs/pilot payment-review resolve \
  --invoice "$INVOICE_ID" --tx-id "$PAYMENT_TX" --note "Treasury case reference and outcome"
```

Review records retain the expected terms, actual amount, finalized block or slot, and inclusion time. Resolution stores a private operator note and closes the support item. It leaves invoice eligibility to normal reconciliation. If treasury issues a separate adjustment, record its reference in the operator note.

An unmatched transaction ID can be checked again with `payment-review recheck --invoice "$INVOICE_ID" --tx-id "$PAYMENT_TX"`. Use this for older submissions whose reason was not recorded or for transfers that need another lookup. Proofs for another network, recipient or Solana reference lack a verified link to the invoice. Review their transaction details separately with treasury. After the Solana automatic discovery window, use the customer's submitted signature to review a late transfer.

## Prepare a mainnet checkout environment

Use a fresh data directory and pass `--environment mainnet` to each command that operates on it. The first command binds its order database to that environment. Existing unmarked databases belong to the pilot, and commands without an environment flag continue to use pilot mode.

Use the same rail configuration structure as the pilot. Configure the native rails you intend to accept. Ethereum Mainnet uses `ethereum-mainnet` with chain ID 1, BNB Smart Chain Mainnet uses `bsc-mainnet` with chain ID 56, and Solana Mainnet uses `solana-mainnet` with its pinned genesis hash. Import a separate public deposit address pool for each mainnet EVM rail and set a separate merchant-controlled public `recipient` for Solana. Keep signing keys outside the service. [Ethereum execution API](https://ethereum.org/developers/docs/apis/json-rpc/) · [BNB Smart Chain RPC](https://docs.bnbchain.org/bnb-smart-chain/developers/json_rpc/json-rpc-endpoint/) · [Solana cluster genesis hashes](https://github.com/solana-labs/solana/blob/master/sdk/src/genesis_config.rs)

Run a one-time RPC check with your mainnet configuration.

```bash
python -m avatar_service --data runs/mainnet --environment mainnet \
  rail-health --config /path/to/mainnet-rails.json --once
```

The command reports readiness per configured rail and exits with status 1 when any rail is unavailable or the configuration has no rails. It reads the RPC chain identity and finalized state. The maximum acceptable age of the finalized head is 30 minutes on Ethereum and two minutes on BNB Smart Chain and Solana. After the check, run `rail-health` without `--once` alongside the API, reconciler, renderer, and live rate refresher when configured.

Optionally add up to two independent providers to any rail with `"rpc_fallback_urls": ["https://backup.example/chain"]`. Keep the preferred provider in `rpc_url`. Qualify each provider for the same network, finalized blocks, and historical transaction lookup. For Solana Pay, also verify that each provider can read finalized signature history by reference. Public RPC endpoints are suitable for read-only development checks and can enforce usage limits. [Solana RPC endpoint guidance](https://solana.com/developers/docs/rpc) · [BNB Smart Chain endpoints](https://docs.bnbchain.org/bnb-smart-chain/developers/json_rpc/json-rpc-endpoint/)

Every new mainnet invoice requires a successful probe against at least one RPC in the current provider list within two minutes. A changed provider list or an unavailable or stale response from every provider pauses new invoices for that rail. The reconciler restarts an unavailable or inconclusive payment or refund lookup from the beginning on the fallback provider. Conflicting chain evidence leaves the transfer pending for another check. If the provider changes during a paginated Solana Pay lookup, the scan starts again from its last completed checkpoint. Keep the reconciler running for existing orders and restart it after changing its RPC configuration.

The continuous reconciler also reports a completed pass per network. A new mainnet invoice needs a pass in the previous 60 seconds from a reconciler with the current provider list. Each network runs independently. An offline or stalled reconciler pauses new invoices on its network, and previously issued invoices continue to accept transaction references. A single `reconcile --once` can process existing work without advertising a continuous verifier.

```bash
python -m avatar_service --data runs/mainnet --environment mainnet \
  controls reconciliation-health --config /path/to/mainnet-rails.json
```

The command shows the last completed pass in Unix seconds for each configured network. It exits with status 1 if a configured network has no recent pass. Use `rail-health` separately to check live RPC identity and finality. Both conditions must be present for an otherwise eligible rail to accept a new invoice. Studio refreshes the available networks while verification is paused.

Keep access to the original receiving addresses for outstanding payments and refunds. Before exposing the checkout to customers, exercise payment, generation, private VRM import, and refund with a controlled order on each rail.

Sustained price-feed access, live payment rehearsals, and mainnet settlement remain release work in the [paid-generation specifications](paid-generation/README.md).

## Publish order terms

Publish the merchant's approved UTF-8 order terms before opening mainnet checkout. Use a new revision for each change. Studio displays the full document and asks the customer to accept it before creating an invoice. The order retains the original text, revision, digest, and UTC acceptance time.

```bash
python -m avatar_service --data runs/mainnet --environment mainnet \
  terms publish --revision release-v1 --file /path/to/approved-order-terms.txt
python -m avatar_service --data runs/mainnet --environment mainnet terms show
```

The document can be up to 64 KiB. Publish again with the same revision and identical content to retry a failed response. Use a new revision to replace the active document. View an archived version with `terms show --revision release-v1`. A pilot can use the same workflow for a test document. A pilot with no published document continues to accept the original test checkout format.

For orders entered on the customer's behalf through the CLI, attach the revision and digest the customer already accepted using `checkout --terms-revision ... --terms-sha256 ...`. Submission of an obsolete revision requires a new review, while a retry of an existing invoice returns its original terms.

## Control checkout, rendering, and inference cost

Inspect or change the operator controls using the same data directory and payment environment as the API and worker.

```bash
python -m avatar_service --data runs/pilot controls status
python -m avatar_service --data runs/pilot controls set --checkout paused
python -m avatar_service --data runs/pilot controls set --renderer paused
python -m avatar_service --data runs/pilot controls set --checkout open --renderer open
```

The checkout pause blocks new invoices and keeps order history, payment reconciliation, and idempotent retries available. The renderer pause blocks new claims and lets the active render finish. Orders already paid remain queued.

Check the renderer from the same data directory as the API.

```bash
python -m avatar_service --data runs/mainnet --environment mainnet controls renderer-health
```

The command exits with status 0 when the worker has reported within 20 seconds and its active claim, if any, still has a valid lease. It exits with status 1 for an offline worker or a stalled claim and reports the last heartbeat and lease deadline in Unix seconds. `claims_paused` reports an operator or recovery hold separately. Run the worker continuously to keep its heartbeat current. The mainnet worker checks that Blender and any configured runtime validator are executable before reporting readiness.

An offline renderer pauses new mainnet invoices while the API continues to serve existing orders. Previously issued invoices can still settle and paid lines remain queued. Studio shows the reason and the checkout catalog resumes after the worker reports again. Mainnet sketch orders also require a configured model, a credential for remote providers, and available inference capacity. Check actual provider authentication and vision compatibility with a test sketch before launch. The API's `/readyz` continues to report whether the order database is readable.

Set the daily inference limit and the conservative cost reservation for one sketch in USD millionths. The example uses synthetic amounts. Base the reservation on the selected provider and model, including image input, prompt, and the worker's 4,096-token response cap. Charge the reservation to its UTC day when the worker first claims a sketch for inference. Compare the recorded reservations with provider billing before using them for pricing or forecasting. [OpenAI Responses token limit](https://developers.openai.com/api/reference/python/resources/responses/methods/create) · [Claude Messages token limit](https://platform.claude.com/docs/en/api/typescript/messages/create)

```bash
python -m avatar_service --data runs/pilot controls set --daily-limit-micros 2000000 --per-call-micros 100000
```

The service accounts for already accepted sketches before issuing a new sketch invoice. Ongoing payments still reconcile when a daily limit is reduced. Paid sketches wait in the queue until there is capacity, and jobs with saved recipes can continue. Set the daily limit to zero to pause new sketch inference. Mainnet requires an explicit inference budget before accepting new sketch orders. A timed-out request keeps its reservation. The worker records that request before contacting the provider so a restart or operator retry cannot silently send it again.

### Reconcile provider usage

```bash
python -m avatar_service --data runs/pilot controls usage --date 2026-12-01
python -m avatar_service --data runs/pilot controls usage --job "$JOB_ID" --prices prices.json
python -m avatar_service --data runs/pilot controls recover-receipts --job "$JOB_ID"
```

The UTC report groups dispatches by their reservation date. Each row includes the reserved amount, provider and requested model, observed status, and any request or response IDs supplied by the provider. Where the provider reports usable token counts, the report shows input and output totals and the available cache or reasoning breakdown. For Claude, the total input includes uncached tokens plus cache reads and writes. Some compatible providers omit the breakdown. [OpenAI Responses usage fields](https://developers.openai.com/api/reference/python/resources/responses/methods/create) · [OpenAI-compatible Chat Completions usage fields](https://developers.openai.com/api/reference/typescript/resources/chat/subresources/completions/methods/create) · [Claude prompt-cache accounting](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance)

Reported token counts support reconciliation against the provider's billing records and rates. The report keeps successful replies without usable usage, HTTP errors, and interrupted requests visible alongside metered dispatches. Its token totals sum only metered dispatches. Reservations continue to govern the day's inference budget, including calls where usage remains unknown.

The recipe subprocess writes a private receipt before parsing the proposed recipe. A worker restart imports receipts left by interrupted attempts. Use `recover-receipts` between renders to recheck earlier attempts on disk without calling the provider. The backup includes unresolved receipt files and the SQLite ledger. Provider credentials, sketches, prompts, and response text stay outside the receipt and usage report.

### Estimate inference spend in USD

Pass `--prices` to the job or UTC-day report to add per-dispatch and aggregate estimates. The rate card matches the provider, model ID returned in the response, and service tier exactly. Use `null` for a provider that omits the tier only when its applicable rates are known. Archive the file used for each date range. Reports include its SHA-256.

The following example covers OpenAI Standard GPT-6.1 Terra requests up to 272,000 input tokens. Verify the rates and the exact model and tier returned for your account before use. [GPT-6.1 Terra rates](https://developers.openai.com/api/docs/models/gpt-6.1-terra)

```json
[
  {
    "provider": "openai",
    "model": "gpt-6.1-terra",
    "service_tier": "default",
    "max_input_tokens": 272000,
    "usd_per_million": {
      "input": "1",
      "cached_input": "0.05",
      "output": "5",
      "cache_write_30m": "1.25",
      "cache_write_12h": "2.50"
    }
  }
]
```

Quote rates as decimal strings. `cache_write_5m` and `cache_write_1h` are also supported for Claude. Use a generic `cache_write` rate when it applies to all writes left after the explicitly priced categories have been counted. The estimate treats omitted optional cache counters as zero and prices reasoning tokens within the output total. Configure only rates whose applicable dimensions are available in your provider's receipts. When a dispatch has missing usage, an unknown model or tier, an unsupported input length, or cache writes without a matching rate, its estimate is `null`. In that case `known_usd` remains a subtotal and `total_usd` is `null`.

For a standalone build, add `--record-provider-usage` to the sketch command and pass the resulting private receipt to the same calculator.

```bash
python -m avatar_service.inference_cost --provider openai \
  --receipt runs/crimson-warden/provider-receipt.json --prices prices.json
```

These estimates cover token inference. Use provider billing records for reconciliation. Rendering, storage, treasury costs, taxes and discounts are tracked separately for the delivered avatar.

## Manage data-volume capacity

```bash
python -m avatar_service --data runs/pilot controls storage
python -m avatar_service --data runs/pilot controls storage --minimum-free-mib 512 --per-job-mib 64
```

The default free-space floor is 512 MiB and the default estimate per reserved character is 64 MiB. Use the workspace size measured on the render host to adjust the estimate. Checkout checks available bytes above the floor across all reserved jobs and the proposed batch before assigning a payment destination. Unpaid jobs release their reservation after the reconciliation grace period. Paid work awaiting a render or a retry keeps its reservation.

The worker checks the space for one render independently of the checkout calculation. It holds paid jobs in the queue while the volume is short on space and checks again on its next pass. Order history, proof verification, and downloads continue on the same data root. Use a single data filesystem for SQLite, inputs, temporary files, and rendered artifacts. An out-of-space render is recorded as `storage_exhausted` when the database can still be updated.

## Measure delivery times

```bash
python -m avatar_service --data runs/pilot controls delivery
```

The report shows median and p95 seconds from the successful renderer claim to publication, and from verified settlement to publication. It uses recent verified VRM deliveries, with up to 60 samples per input mode from the last 14 days. Sketch attempts that call a provider and attempts from a saved recipe have separate samples.

Studio can show an estimated delivery range for a paid character in the queue when the worker is available and there are at least five measured deliveries for the character's input mode and each mode ahead. The estimate uses the single renderer's account rotation, remaining inference capacity, and recent timing range. Paused jobs and jobs behind an overdue current render stay queued without a time estimate. The order view updates its estimate when it refreshes.

Once a job starts, Studio shows the stage reported by the worker. A new sketch can pass through recipe generation, Blender rendering, and validation. A saved recipe begins at rendering. Short stages can complete between polls. After publication the order shows the actual completion time alongside any download deadline.

## Review paid pilot economics

Run the report for an inclusive UTC date range. Use the mainnet environment option only with a mainnet order database.

```sh
python -m avatar_service --data runs/pilot controls economics \
  --from 2026-12-01 --through 2026-12-07
```

The report selects orders by the date the verifier committed settlement. Each group uses one payment network, invoice currency, and currency precision. It shows the original fiat value on the invoice, confirmed refunds at that same value, and open refund allocations. It also shows paid and delivered counts, refund rate, claim-to-ready and paid-to-ready times for measured deliveries, and provider usage and reservations. Delivery and refund status reflect the current snapshot, including events after the cohort period. The payment-review counts use observation dates, so they include short, late, or excess transfers on unpaid invoices.

For contribution and cost per delivered character, add `--costs /path/to/paid-cohort-costs.json`. Enter costs reconciled to the selected cohort in its invoice currency. The example uses synthetic amounts in USD cents.

```json
[
  {
    "network": "ethereum-sepolia",
    "currency": "USD",
    "fiat_decimals": 2,
    "costs_minor": {
      "inference": 12,
      "render": 18,
      "storage_transfer": 15,
      "support": 25,
      "treasury_fx": 30
    }
  }
]
```

Use provider billing for inference, measured host cost and electricity for rendering, and reconciled transfer and conversion costs for treasury. Add explicit zeroes for categories that incurred no cost. Unknown costs may be omitted. Until every category is supplied, cost, contribution, and margin totals remain empty. Reservations are reported independently as budget data. Cost per delivered line divides the supplied cohort cost by the actual delivered count, and contribution subtracts that cost from the invoice value after confirmed refunds. Rates are in basis points. Pilot testnet invoice values are reference data for the price review.

## Manage download windows

Choose a window that matches the published order terms. The setting applies to new invoices. Studio displays it before checkout and shows the deadline after each character is ready. Each window starts at verified publication and lasts the agreed number of 24-hour days. Update Studio before enabling a finite window. Choose a duration from 1 to 3650 days or use `retention set --unlimited` for future invoices without deadlines. New installations default to unlimited.

```sh
python -m avatar_service --data runs/pilot retention status
python -m avatar_service --data runs/pilot retention set --days 30
python -m avatar_service --data runs/pilot retention purge
python -m avatar_service --data runs/pilot retention purge --job job-EXAMPLE --apply
```

Replace `job-EXAMPLE` with an ID from the preview. The preview lists the manifest paths and expected sizes for expired jobs. `--apply` removes matching files from those publications and reports files already absent and any failures. Run it between renders. A failed or interrupted cleanup can be retried. Orders, payment and refund records, and Registry drafts remain available. Internal attempt files, input uploads, and existing backup copies follow their own retention procedures.

Use `checkout --download-days N` for a CLI invoice when the buyer has agreed to a finite window. If the policy changes before checkout, have the buyer review the updated window. A replay of the original request uses the existing invoice and its original promise.

## Back up and restore paid orders

Create each backup in a new directory on the backup volume. The destination's parent must exist. The command acquires the renderer slot while building the snapshot. Run it between renders or briefly stop the worker. The API and reconciler can continue to use the source database. [SQLite Online Backup API](https://sqlite.org/backup.html)

```bash
python -m avatar_service --data runs/pilot backup --output /mounted-backup/avatars/pilot-2026-12-01
python -m avatar_service --data /mounted-backup/avatars/pilot-2026-12-01 backup-verify
```

The backup directory contains a standalone SQLite snapshot, paid order and refund history, published artifacts still within their download window at the snapshot time, and the uploads and recipe checkpoints needed by recoverable jobs. Expired uploads without a recoverable job, worker logs, staging directories, environment variables, and RPC configuration are outside the backup. Keep the copy private and on storage separate from the live service. For mainnet, pass `--environment mainnet` to each command before its action.

Restore into a new data directory, then inspect its recovery status.

```bash
python -m avatar_service --data runs/recovered restore --source /mounted-backup/avatars/pilot-2026-12-01
python -m avatar_service --data runs/recovered recovery status
```

Restored orders and any delivered files still within their original windows are available to their owners. New invoices and renderer claims stay paused. The restore retires all EVM addresses that the snapshot shows as unassigned. An address from that pool may have been issued after the snapshot. Keep the original assigned addresses available for reconciliation of existing invoices. On mainnet, the restore preserves archived order terms and clears their active publication. Confirm the current approved text and publish it before reopening checkout.

Before resuming, compare the snapshot time with treasury and provider records. Reconcile outstanding proofs and refunds, check attempts that may have run since the snapshot, and import freshly provisioned EVM receiving addresses. The reconciler can verify later payments for invoices present in the snapshot. Recover newer orders separately from treasury and customer records. Registry drafts and their files require a Registry backup. After recording the outcome of the reconciliation, resume the restored service.

```bash
python -m avatar_service --data runs/recovered recovery resume --note "Treasury and worker reconciliation reference"
```
