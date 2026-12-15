# GenLayer SLA Escrow (`genlayer-sla-escrow`)

A reusable **On-Chain API SLA & Uptime Escrow** Intelligent Contract primitive built for [GenLayer](https://genlayer.com). It locks native `GEN` collateral in on-chain escrow and enforces real-world API service-level agreements (SLAs) across multiple decentralized validators using all three GenLayer **Equivalence Principle** modes (`strict_eq`, `prompt_comparative`, and `prompt_non_comparative`).

---

## Why This Primitive?

Traditional smart contracts cannot verify off-chain API health, interpret status pages, or adjudicate incident root causes without trusting centralized oracles or brittle webhooks. **GenLayer SLA Escrow** removes centralized SLA arbitrators by letting GenLayer validators independently fetch live HTTPS endpoints, inspect unstructured payloads/status pages with LLMs, reach consensus on SLA compliance, slash collateral on confirmed breaches, and adjudicate provider/client disputes trustlessly on-chain.

### Core Capabilities

- **Payable Collateral Escrow (`@gl.public.write.payable`)**: Clients lock `GEN` (`gl.message.value`) for a fixed term (`duration_secs`), configurable slash penalty (`penalty_bps`), breach threshold (`max_breaches`), and dispute challenge window (`challenge_window_secs`).
- **Three Consensus Verification Modes**:
  1. `check_endpoint_strict` (`gl.eq_principle.strict_eq`): Zero-LLM deterministic HTTP status + literal marker verification for structured JSON health endpoints.
  2. `check_sla_comparative` (`gl.eq_principle.prompt_comparative`): Every validator fetches the live endpoint and runs its LLM against `sla_spec`; validators compare structured JSON verdicts under a semantic equivalence `principle`.
  3. `verify_incident_non_comparative` (`gl.eq_principle.prompt_non_comparative`): Leader gathers snapshots of both the API endpoint and an external incident report URL and drafts a structured verdict; validators judge the leader's output against objective `criteria`.
- **Full Dispute & Claim Lifecycle**:
  - Contested breaches enter `DISPUTED`, blocking premature payout (`finalize_settlement`) until `adjudicate_dispute` resolves the `DisputeRecord` (`UPHELD` or `REJECTED`) using live web + non-comparative validator consensus.
- **Structured Storage & Safe Withdrawals**:
  - Typed `@allow_storage @dataclass` models (`Agreement`, `CheckRecord`, `DisputeRecord`) indexed by `TreeMap`.
  - Pull-payment `claimable_balances` using Checks-Effects-Interactions (`withdraw()` clears balance before calling `gl.get_contract_at(sender).emit_transfer(...)`), plus proportional slash capping so slashes never exceed remaining collateral.

---

## Consensus & State Machine Architecture

```mermaid
stateDiagram-v2
    [*] --> ACTIVE: create_agreement() [payable]
    ACTIVE --> ACTIVE: healthy probe / breach_count < max_breaches
    ACTIVE --> PROVISIONAL_BREACH: breach_count >= max_breaches
    ACTIVE --> DISPUTED: raise_dispute()
    PROVISIONAL_BREACH --> DISPUTED: raise_dispute() within challenge_window
    DISPUTED --> PROVISIONAL_BREACH: adjudicate_dispute() -> UPHELD
    DISPUTED --> ACTIVE: adjudicate_dispute() -> REJECTED
    ACTIVE --> SETTLED: finalize_settlement() after expires_at
    PROVISIONAL_BREACH --> SETTLED: finalize_settlement() after challenge_window
    SETTLED --> [*]: withdraw() [CEI emit_transfer]
```

### Design Choices & Consensus Safety

1. **Untrusted Web Payload Isolation**: HTTP bodies fetched via `gl.nondet.web.get` are bounded (`MAX_WEB_BODY_BYTES = 16384`), decoded safely with `errors="replace"`, and clearly delimited in prompts so arbitrary remote text cannot corrupt JSON schema validation.
2. **Graceful Outage Handling**: Network errors and timeouts inside `nondet` probe closures return structured `{"healthy": False, "http_status": 0, ...}` verdicts rather than aborting the transaction—ensuring actual outages are recorded as SLA breaches.
3. **Slash Capping & Pull-Payment Safety**: Repeated breaches cannot over-slash past `escrow_amount`. Settlements credit `claimable_balances` and require explicit `withdraw()` so a reverting recipient contract cannot block settlement for the counterparty.

---

## Repository Structure

```text
genlayer-sla-escrow/
├── contracts/
│   └── sla_escrow.py          # GenLayer Intelligent Contract (py-genlayer)
├── tests/
│   ├── mock_genlayer.py       # In-memory GenVM & Equivalence Principle test shim
│   └── test_sla_escrow.py     # Unit tests covering full lifecycle & consensus modes
├── scripts/
│   └── deploy_and_verify.mjs  # GenLayer Studio deployment & live verification runner
├── LICENSE
└── README.md
```

---

## Contract API Summary

| Method | Type | Consensus / Role | Description |
| --- | --- | --- | --- |
| `create_agreement(...)` | `write.payable` | Deterministic | Lock `GEN` escrow and register SLA terms. |
| `top_up_escrow(agreement_id)` | `write.payable` | Deterministic | Client adds collateral while `ACTIVE`. |
| `check_endpoint_strict(agreement_id)` | `write` | `gl.eq_principle.strict_eq` | Deterministic HTTP 2xx + substring probe. |
| `check_sla_comparative(agreement_id)` | `write` | `gl.eq_principle.prompt_comparative` | Multi-validator web + LLM semantic SLA check. |
| `verify_incident_non_comparative(id, url)` | `write` | `gl.eq_principle.prompt_non_comparative` | Leader/validator root-cause check across endpoint + incident URL. |
| `raise_dispute(id, claim, evidence_url)` | `write` | Deterministic | Client/provider opens dispute before challenge window closes. |
| `adjudicate_dispute(agreement_id)` | `write` | `gl.eq_principle.prompt_non_comparative` | Validators adjudicate `OPEN` dispute against live web evidence. |
| `finalize_settlement(agreement_id)` | `write` | Deterministic | Allocate remaining escrow & slashes into `claimable_balances`. |
| `withdraw()` | `write` | Deterministic | Withdraw settled `claimable_balances` via `emit_transfer`. |
| `get_agreement`, `get_check`, `get_dispute`, `get_claimable`, `get_stats` | `view` | Read-only | Inspect escrow, probe history, disputes, and balances. |

---

## Running Local Tests

Requires Python 3.10+ (uses standard library `unittest`, zero external Python dependencies needed):

```bash
python -m unittest discover -s tests -v
```

## Deploying & Verifying on GenLayer Studio

Using Node 22+ with `genlayer-js` (configured via `GENLAYER_KEY_FILE` pointing to your local EVM/Studio key file):

```bash
node scripts/deploy_and_verify.mjs
```

The verification script deploys `contracts/sla_escrow.py` to GenLayer Studio (`studionet`, chain `61999`), creates a payable SLA escrow agreement, executes both `check_endpoint_strict` and `check_sla_comparative` against a live public HTTPS endpoint across Studio validators, and verifies final on-chain state via `@gl.public.view` getters.
