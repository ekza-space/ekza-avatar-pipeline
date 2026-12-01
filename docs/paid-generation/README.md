# Paid avatar generation specifications

Status **Proposed**. These documents define the first remotely operated paid release of Ekza Avatar Pipeline.

| Specification | Decision |
| --- | --- |
| [Product and rollout](product.md) | Sell a fixed avatar generation package per character, with bounded batch checkout in Studio. |
| [Service API and queue](service.md) | Use FastAPI and separate supervised worker processes on one host. Store orders, jobs, and capacity in local SQLite. |
| [Payment verification](payments.md) | Verify native ETH, SOL, and BNB on their respective networks. Grant rendering eligibility in the same database transaction that records settlement. |

The first release builds on the existing [avatar CLI](../../avatar_harness.py), the [Blender worker](../../pipeline/build.py), and the [asset verifier](../../pipeline/verify.py). The Studio integration imports a completed draft and keeps game publication in the existing review workflow.

Use the [three-network rehearsal](../local-paid-pilot.md#rehearse-the-three-payment-networks-locally) to verify signed checkout, native transfer verification, Blender delivery, refunds, and recovery with isolated fixtures. The rollout milestones also require operator testnet and production exercises.

```mermaid
flowchart LR
    Studio["Ekza Studio"] -->|"Authenticated checkout and status"| API["FastAPI"]
    API --> State[("Local SQLite")]
    Chain["Ethereum, Solana, BNB Smart Chain"] -->|"Read-only evidence"| Verifier["Payment reconciler"]
    Verifier -->|"Atomic settlement and queue admission"| State
    State -->|"Paid jobs with leases"| Worker["Avatar and Blender worker"]
    Worker --> Files["Verified artifact storage"]
    API --> Files
```
