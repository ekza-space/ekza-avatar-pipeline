# Payment rails and verified settlement

## Supported offer

The first release accepts direct native transfers. Ethereum mainnet uses ETH, Solana mainnet uses SOL, and BNB Smart Chain mainnet uses BNB. Run pilots with Sepolia, Solana Devnet, and BSC Testnet in separate environments. Identify networks by a configured EVM chain ID or Solana genesis hash. Label the network and asset explicitly in Studio. BSC mainnet and testnet use chain IDs 56 and 97. [Ethereum JSON-RPC](https://ethereum.org/developers/docs/apis/json-rpc/) · [Solana getGenesisHash](https://solana.com/docs/rpc/http/getgenesishash) · [BNB Smart Chain network configuration](https://docs.bnbchain.org/bnb-smart-chain/developers/wallet-configuration/)

ERC-20, SPL tokens, internal EVM transfers, bridges, exchange integrations, pooled wallets, and author payout are future rails. Only enable an asset once treasury operations can account for it. Wallet custody, signing, sweeping and outbound refunds are handled by a separate merchant treasury system. The pipeline needs public receiving information and read-only chain access. It never requests a private key or seed phrase.

## Payment interface

Implement an adapter for each configured rail, with a shared EVM implementation where appropriate. The core invokes four operations.

| Operation | Contract |
| --- | --- |
| `prepare(invoice)` | Assign public payment instructions for the immutable invoice ID. Repeated calls return the same destination or reference. |
| `discover(invoice, cursor)` | Return candidate transaction IDs and a stable cursor when an index is available. Discovery never verifies payment. |
| `verify(invoice, transaction_id)` | Return a typed observation such as not found, confirming, valid finalized, invalid, or temporarily unavailable. A valid result includes canonical network, transaction ID, amount, recipient, match reference, block identity and on-chain inclusion time. |
| `health()` | Check remote network identity, finality support and usable history. Report degraded rails so the checkout service can pause issuing new invoices. |

The core owns price, cutoff, settlement, ledger, and eligibility. An adapter can neither mark an invoice paid nor start a job. Maintain a fake adapter for local and CI tests. Duplicate hints and callbacks can schedule reconciliation but must pass the same independent RPC verification.

## Invoice and amount

Persist invoice ID, environment, checkout owner, authorized lines and allocations, SKU and terms revisions, fiat currency and amount, rate source and timestamp, native asset and amount, network identity, receiving address, optional reference, and the UTC inclusion window `[opened_at, expires_at)`. Freeze these fields when publishing the payment instructions. The rate applies to the invoice only during its window. Compute amounts in integer atomic units and rates in fixed-precision decimal. Round the quoted native total up to the next atomic unit, and assign any allocation remainder deterministically so line allocations sum to the total. Use canonical unsigned decimal strings for atomic amounts on the wire and in storage to avoid JSON floating-point and SQLite integer overflow.

Display the exact amount and network separately from gas or transaction fees. Store the fiat value for the receipt independently of current market rates. Initial defaults are a fifteen-minute inclusion window and thirty more minutes of reservation grace for finality and reconciliation. Revise timing per rail before the paid pilot. Validity depends on canonical inclusion time. Observations may settle after the window if inclusion was in time. A missing or inconsistent chain timestamp requires reconciliation. After the grace window release unpaid capacity, retain the invoice and its match identifier, and preserve the ability to settle a timely proof discovered later. Pause new checkout if admitting recovered paid work exceeds a cap.

Use invoice states `open`, `confirming`, `settled`, and `expired`. For finalized native transfers bound to the invoice, keep the actual amount, block, timestamp, and reason in a payment review. Short, excess, early, late, and additional transfers use the same review workflow. Split transfers are reviewed individually. An unmatched submission can be investigated with the order reference and submitted transaction ID. Preserve a receipt of any payment already granted so the same transaction cannot unlock future work.

## Ethereum and BNB Smart Chain

- Assign each invoice a distinct native receiving address from a treasury-managed pool of public addresses. Reserve the address transactionally and never recycle it across invoices or the configured EVM rails. Disable new invoices when the pool is exhausted. Use supported direct wallet transfers to these receiving accounts. Account for address management and sweeping fees when pricing this rail. The first release supports user-submitted transaction hashes and can add address-index discovery later.
- Check `eth_chainId` against the configured network. Read the transaction and receipt using `eth_getTransactionByHash` and `eth_getTransactionReceipt`. Check that transaction and successful receipt match exactly, including the transaction hash, recipient and block hash. Require an outer native transfer to the assigned address with empty calldata and exact `value` in wei. Resolve the inclusion block for its timestamp. A pending receipt, a reverted transaction, or a contract event on its own grants no eligibility.
- Read the configured chain's finalized reference with `eth_getBlockByNumber("finalized", false)`. Require the receipt height to be at or below it and the canonical block at the receipt height to match the receipt hash. Qualify finalized support and semantics for each provider and network on its test environment. An unavailable lookup can restart on a backup RPC, with chain identity and all transaction evidence read from that provider. Conflicting canonical evidence leaves the proof pending. [Ethereum JSON-RPC receipts and block tags](https://ethereum.org/developers/docs/apis/json-rpc/) · [BSC finality behavior](https://docs.bnbchain.org/bnb-smart-chain/introduction/)

## Solana

- Issue a Solana Pay transfer request with the configured treasury recipient, amount and a fresh unique 32-byte invoice reference. Use a matching base58-encoded public key in the request and discover candidates with `getSignaturesForAddress(reference)`. Bind the reference to the exact supported transfer instruction as a read-only, non-signer account. A reference in a memo or another instruction is insufficient. [Solana Pay transfer requests](https://solana.com/developers/docs/tools/solana-pay/specification/version1-1) · [getSignaturesForAddress](https://solana.com/docs/rpc/http/getsignaturesforaddress)
- Verify the selected cluster with `getGenesisHash`. Read `getTransaction` at `finalized` commitment, with `maxSupportedTransactionVersion: 0` and unambiguous account resolution for legacy or v0 messages. Check the signature, `meta.err == null`, finalized slot and block time. Decode the top-level System Program transfer and require exactly one supported payment transfer with the intended recipient, exact lamports and the bound invoice reference. Resolve lookup-table account indices for v0. Do not infer payment from an account balance change, an inner instruction or a UI-rounded amount. [Solana getTransaction](https://solana.com/developers/docs/rpc/http/gettransaction) · [Solana RPC transaction structures](https://solana.com/developers/docs/rpc/json-structures)

## Settlement and exceptional cases

Reconciliation polls with bounded concurrency and backoff. RPC timeouts and temporarily missing history leave an invoice pending. On provider disagreement or an apparent post-settlement inconsistency, preserve the audit record and pause that rail for operator review. Reorgs before settlement remove the observation from confirming and trigger a fresh verification.

For an eligible finalized observation, use a single SQLite write transaction to lock or compare the current invoice state, insert a settlement record, append the ledger entry, create an entitlement for every listed job and move the jobs to `queued`. Enforce unique keys for `(environment, network_id, tx_id)`, for the invoice's settlement, and for each job's entitlement. The first release accepts at most one payment event per transaction. Failed verification attempts do not consume the settlement key. A replay of the same invoice and proof returns the existing settlement. A conflicting claim on a consumed proof goes to reconciliation. A crash before commit exposes none of these records, and a crash after commit can safely replay.

Record the observed chain data, inclusion and verification times, evidence digest, consumer invoice, applied allocations, and any refund or adjustment as auditable entries. No administrative endpoint may turn a submitted hash into settled money without accepted evidence. Treasury staff review exceptions and refunds outside the automated verifier. Confirm the refund destination through the merchant workflow, especially for payments originating from exchanges. Record the outgoing transaction reference and line amount so duplicate refunds remain detectable.

Run continuous mainnet reconciliation for every network offered in Studio. Each network completes its own passes for discovery, submitted proofs, and refunds. The reconciler binds its last completed pass to the active provider list. New sales on a network require both a recent completed pass and a current RPC finality probe. Existing proofs remain available for verification after restart. A recovered snapshot starts without reconciliation readiness.

For payment exceptions, the operator can list and close review items from the service CLI. Closing a review records the treasury outcome and preserves the evidence. The customer sees the reason and amount on the existing order, and internal notes stay private. See the [operator walkthrough](../local-paid-pilot.md#review-transfers-that-did-not-settle-an-invoice).

## Acceptance cases

| Case | Expected result |
| --- | --- |
| Valid direct payment on each test rail | Shows confirming until network finality, then grants one entitlement per invoice line. |
| Matching amount on a different network, wrong asset or recipient, failed execution, or missing Solana instruction reference | No job becomes eligible. |
| Receipt disappears before finality, RPC stalls, wrong cluster, or canonical block hash changes | Reconciliation waits or returns a typed exception. |
| Inclusion before expiry with finality afterwards, including after server restart | Settles once using the locked amount and original invoice. |
| Late, short, excess, split or ambiguous payment | Stays out of the queue and appears in support review. |
| Same proof submitted twice, across accounts or concurrently, or crash on either side of settlement commit | One settlement and one entitlement per line. |
| One rendered line fails in a paid batch | Successful lines remain downloadable and the failed line has a documented review and refund allocation. |
