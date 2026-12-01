# Paid avatar generation

## Offer

Sell one stylized, rigged character generation per checkout line. The customer provides a sketch or a saved recipe and selects an OMOBA class for the game export. They receive an editable Blender scene, a standard VRM 1.0 model, an OMOBA GLB, an import manifest, and a four-view preview with validation results. Describe the current Shape Parade presets at purchase, including the available hood, cape, and plate armor options. Custom geometry and OMOBA publication approval are separate services.

Studio supports a batch of one to eight characters under one checkout and one invoice. Each line has independent progress, validation, download, and refund eligibility. The service runs at most one local Blender build at a time initially. Batch acceptance means all paid lines are admitted to the queue with durable job IDs.

## Customer journey

1. Sign in to Ekza Studio. Upload a sketch or enter a saved recipe, choose a class, fill in author and usage options, and add up to eight lines. Validate the inputs and show the deliverables.
2. Select Ethereum, Solana, or BNB Smart Chain from the enabled networks. An immutable checkout displays the fiat reference total, exact native amount, network and recipient, payment instructions, expiry, and the separate network fee. Reserve capacity before displaying payment instructions.
3. Sign and send the payment from a wallet. The verifier discovers it where the network adapter supports discovery. Studio also accepts a transaction ID to help locate payment. The customer can leave and resume the checkout from their account.
4. Show funding, finality, rendering, and delivery as separate states. Explain how to resolve expired, short, or excess payments. Display a support reference for each exceptional case.
5. Preview or download each verified result as it completes. Studio can import the result as a draft. Show the delivery and download expiry dates in Studio and the receipt record.

Required UI states include capacity unavailable, awaiting payment, confirming, queued, generating recipe, rendering, validating, ready, and attention required. A paid line retains its entitlement during outages. Polling and page reloads read the same checkout and job IDs.

## Price and cost policy

- Start with one server-side SKU and a known internal provider/model per SKU revision. Publish a price per character in a configured fiat reference currency. Price the entire batch once and record per-line fiat and native allocations in the invoice. The customer sees the total before paying.
- Base the pilot price on measured inference, render time and electricity, storage and transfer, support and refunds, FX margin, and treasury settlement costs. Review margin by rail. The development fixtures use synthetic prices. Set the retail amount and margin before the paid pilot.
- Lock inputs and price revision at checkout. Use a recent configured rate source, a short configurable invoice window, a deterministic rounding rule, and a rail-specific minimum when the transaction fee would make a small purchase impractical. When price data is stale, pause new invoices on that rail.
- Apply daily inference spend limits and per-account in-flight limits. Keep paid entitlements durable when spend limits or capacity pause dispatch. Report the pause and keep support visible in Studio.
- Show an estimated queue time based on observed runtime and backlog. For the internal pilot, measure median and p95 time from claim to verified output, paid-to-ready time, cost per delivered line, refund rate, and reconciliation exceptions. Set a customer-facing delivery commitment after measuring the pilot.

## Cancellation and refunds

Allow cancellation of a paid line while it is still queued and unclaimed. Record the cancellation and refund eligibility together. If a claim wins the race, the running line follows the support workflow. A terminal service failure creates an operator review for refund or rerun under the existing entitlement. Offer the paid customer partial delivery when other lines succeeded.

The initial product uses an operator-managed refund workflow outside the rendering server. Show the review and refund status to the customer. Record refunded amounts against the original line allocation and reconcile the outgoing reference. The merchant defines the refund terms, timelines, markets, and receipt handling before taking real payments.

## Release milestones

| Milestone | Acceptance |
| --- | --- |
| 1. Remote Studio pilot | Studio creates bounded batches in an isolated test environment, shows status, and imports a verified fixture with a fake payment adapter. Ownership survives restart and is enforced for exports. |
| 2. Payment pilot | Sepolia, Solana Devnet, and BSC Testnet pass the discovery or proof, finality, deduplication, and settlement tests. A two-line test batch creates exactly two paid entitlements. A replayed proof creates zero additional jobs. |
| 3. Paid rollout | Enable rails individually after wallet compatibility, treasury recovery and reconciliation, published prices and service terms, and live-host reliability are verified. Demonstrate the refund review flow, backups and restore, and a full paid checkout within the approved pilot limits. |

Production configuration must declare the supported markets, terms revision, artifact retention, provider policy for uploaded sketches, settlement accounts, price and FX source, and pilot capacity. Operators can pause new checkout or claims independently.
