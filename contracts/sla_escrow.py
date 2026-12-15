# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re

from genlayer import *

MAX_BPS = 10_000
MAX_SPEC_LEN = 1024
MAX_URL_LEN = 512
MAX_CLAIM_LEN = 1024
MAX_WEB_BODY_BYTES = 16_384


def _now_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def _fail(message: str) -> None:
    raise gl.vm.UserError(message)


def _validate_https_url(url: str) -> str:
    if not isinstance(url, str):
        _fail("URL must be a string")
    cleaned = url.strip()
    if len(cleaned) < 10 or len(cleaned) > MAX_URL_LEN:
        _fail("URL length out of bounds")
    if not re.fullmatch(r"https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", cleaned):
        _fail("Valid HTTPS URL required")
    return cleaned


def _decode_body(body: bytes) -> str:
    if not isinstance(body, (bytes, bytearray)):
        return ""
    snippet = bytes(body[:MAX_WEB_BODY_BYTES])
    return snippet.decode("utf-8", errors="replace")


def _extract_json_object(raw: str) -> dict:
    """Parse an LLM response that may be raw JSON or fenced in markdown."""
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2:
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        _fail("Consensus verdict must be a JSON object")
    try:
        parsed = json.loads(text[start : end + 1])
    except ValueError:
        _fail("Invalid consensus verdict JSON")
    if not isinstance(parsed, dict):
        _fail("Consensus verdict JSON must be an object")
    return parsed


@allow_storage
@dataclass
class Agreement:
    """Persistent SLA escrow agreement state stored in a contract TreeMap."""

    agreement_id: str
    client: Address
    provider: Address
    endpoint_url: str
    sla_spec: str
    expected_substring: str
    escrow_amount: u256
    penalty_bps: u256
    max_breaches: u256
    breach_count: u256
    check_count: u256
    slashed_to_client: u256
    released_to_provider: u256
    created_at: u256
    expires_at: u256
    challenge_window_secs: u256
    provisional_at: u256
    status: str  # ACTIVE | PROVISIONAL_BREACH | DISPUTED | SETTLED | CANCELLED


@allow_storage
@dataclass
class CheckRecord:
    """Audit record for each consensus-verified SLA probe."""

    agreement_id: str
    round_index: u256
    checker: Address
    mode: str  # strict | comparative | non_comparative
    healthy: bool
    http_status: u256
    summary: str
    timestamp: u256


@allow_storage
@dataclass
class DisputeRecord:
    """Lifecycle record for a contested SLA ruling."""

    agreement_id: str
    disputant: Address
    claim: str
    evidence_url: str
    status: str  # OPEN | UPHELD | REJECTED
    resolution_note: str
    opened_at: u256
    resolved_at: u256


def _agreement_to_dict(a: Agreement) -> dict:
    return {
        "agreement_id": a.agreement_id,
        "client": str(a.client),
        "provider": str(a.provider),
        "endpoint_url": a.endpoint_url,
        "sla_spec": a.sla_spec,
        "expected_substring": a.expected_substring,
        "escrow_amount": str(a.escrow_amount),
        "penalty_bps": int(a.penalty_bps),
        "max_breaches": int(a.max_breaches),
        "breach_count": int(a.breach_count),
        "check_count": int(a.check_count),
        "slashed_to_client": str(a.slashed_to_client),
        "released_to_provider": str(a.released_to_provider),
        "created_at": int(a.created_at),
        "expires_at": int(a.expires_at),
        "challenge_window_secs": int(a.challenge_window_secs),
        "provisional_at": int(a.provisional_at),
        "status": a.status,
    }


def _check_to_dict(c: CheckRecord) -> dict:
    return {
        "agreement_id": c.agreement_id,
        "round_index": int(c.round_index),
        "checker": str(c.checker),
        "mode": c.mode,
        "healthy": bool(c.healthy),
        "http_status": int(c.http_status),
        "summary": c.summary,
        "timestamp": int(c.timestamp),
    }


def _dispute_to_dict(d: DisputeRecord) -> dict:
    return {
        "agreement_id": d.agreement_id,
        "disputant": str(d.disputant),
        "claim": d.claim,
        "evidence_url": d.evidence_url,
        "status": d.status,
        "resolution_note": d.resolution_note,
        "opened_at": int(d.opened_at),
        "resolved_at": int(d.resolved_at),
    }


class SLAEscrow(gl.Contract):
    """On-Chain API SLA & Uptime Escrow Primitive on GenLayer.

    Combines deterministic GEN escrow accounting (`TreeMap` + `@allow_storage`
    dataclasses + pull-payment withdrawals) with non-deterministic validator
    consensus across live HTTPS endpoints:

    1. `check_endpoint_strict`: fast deterministic probe using `gl.eq_principle.strict_eq`.
    2. `check_sla_comparative`: multi-validator web + LLM semantic probe using
       `gl.eq_principle.prompt_comparative`.
    3. `verify_incident_non_comparative` & `adjudicate_dispute`: leader-proposed
       root-cause analysis verified by validators against explicit criteria via
       `gl.eq_principle.prompt_non_comparative`.
    """

    agreements: TreeMap[str, Agreement]
    checks: TreeMap[str, CheckRecord]
    disputes: TreeMap[str, DisputeRecord]
    claimable_balances: TreeMap[Address, u256]
    total_agreements: u256
    total_escrowed: u256

    def __init__(self):
        self.total_agreements = u256(0)
        self.total_escrowed = u256(0)

    # ------------------------------------------------------------------
    # Escrow Creation & Funding
    # ------------------------------------------------------------------

    @gl.public.write.payable
    def create_agreement(
        self,
        agreement_id: str,
        provider: str,
        endpoint_url: str,
        sla_spec: str,
        expected_substring: str,
        penalty_bps: int,
        max_breaches: int,
        duration_secs: int,
        challenge_window_secs: int,
    ) -> dict:
        """Create and fund a new SLA escrow agreement locking `gl.message.value` GEN.

        Args:
            agreement_id: Unique slug (`[a-z0-9][a-z0-9_-]{1,63}`).
            provider: Provider EVM address receiving payout on SLA fulfillment.
            endpoint_url: Public HTTPS health/API endpoint monitored by validators.
            sla_spec: Natural-language SLA specification evaluated by validators.
            expected_substring: Optional literal string required in response body.
            penalty_bps: Basis points (1..10000) slashed to client per breach event.
            max_breaches: Number of confirmed breaches before triggering provisional breach.
            duration_secs: Agreement active duration in seconds (>= 60).
            challenge_window_secs: Dispute window in seconds after provisional breach (>= 0).
        """
        if not isinstance(agreement_id, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{1,63}", agreement_id
        ):
            _fail("Invalid agreement_id slug")
        if agreement_id in self.agreements:
            _fail("Agreement already exists")

        deposit = gl.message.value
        if deposit == u256(0):
            _fail("Escrow deposit must be greater than zero")

        client_addr = gl.message.sender_address
        provider_addr = Address(provider)
        if provider_addr == Address("0x" + "0" * 40):
            _fail("Non-zero provider address required")
        if provider_addr == client_addr:
            _fail("Client and provider must be distinct addresses")

        clean_url = _validate_https_url(endpoint_url)
        if not isinstance(sla_spec, str) or not (8 <= len(sla_spec.strip()) <= MAX_SPEC_LEN):
            _fail("sla_spec must be 8..1024 characters")
        if not isinstance(expected_substring, str) or len(expected_substring) > 256:
            _fail("expected_substring must be <= 256 characters")

        if not (1 <= penalty_bps <= MAX_BPS):
            _fail("penalty_bps must be between 1 and 10000")
        if not (1 <= max_breaches <= 100):
            _fail("max_breaches must be between 1 and 100")
        if duration_secs < 60:
            _fail("duration_secs must be at least 60 seconds")
        if challenge_window_secs < 0 or challenge_window_secs > 7 * 86_400:
            _fail("challenge_window_secs must be 0..604800")

        now_ts = _now_ts()
        record = Agreement(
            agreement_id=agreement_id,
            client=client_addr,
            provider=provider_addr,
            endpoint_url=clean_url,
            sla_spec=sla_spec.strip(),
            expected_substring=expected_substring,
            escrow_amount=deposit,
            penalty_bps=u256(penalty_bps),
            max_breaches=u256(max_breaches),
            breach_count=u256(0),
            check_count=u256(0),
            slashed_to_client=u256(0),
            released_to_provider=u256(0),
            created_at=u256(now_ts),
            expires_at=u256(now_ts + duration_secs),
            challenge_window_secs=u256(challenge_window_secs),
            provisional_at=u256(0),
            status="ACTIVE",
        )
        self.agreements[agreement_id] = record
        self.total_agreements = self.total_agreements + u256(1)
        self.total_escrowed = self.total_escrowed + deposit
        return _agreement_to_dict(record)

    @gl.public.write.payable
    def top_up_escrow(self, agreement_id: str) -> dict:
        """Allow the agreement client to add additional GEN collateral while ACTIVE."""
        a = self._require_agreement(agreement_id)
        if gl.message.sender_address != a.client:
            _fail("Only agreement client can top up escrow")
        if a.status != "ACTIVE":
            _fail("Agreement must be ACTIVE to top up")
        if gl.message.value == u256(0):
            _fail("Top-up value must be positive")

        a.escrow_amount = a.escrow_amount + gl.message.value
        self.agreements[agreement_id] = a
        self.total_escrowed = self.total_escrowed + gl.message.value
        return _agreement_to_dict(a)

    # ------------------------------------------------------------------
    # Consensus-Verified SLA Probes
    # ------------------------------------------------------------------

    @gl.public.write
    def check_endpoint_strict(self, agreement_id: str) -> dict:
        """Perform a deterministic HTTP status + substring SLA probe via `strict_eq`.

        Ideal for predictable JSON/health endpoints where every validator expects
        identical HTTP status class and literal marker presence without LLM cost.
        """
        a = self._require_active_before_expiry(agreement_id)
        url = a.endpoint_url
        marker = a.expected_substring

        def probe() -> dict:
            try:
                resp = gl.nondet.web.get(
                    url,
                    headers={"Accept": "application/json", "User-Agent": "genlayer-sla-escrow/1.0"},
                )
                code = int(resp.status)
                body = _decode_body(resp.body)
                marker_ok = True if not marker else (marker in body)
                healthy = (200 <= code < 300) and marker_ok
                summary = (
                    f"HTTP {code}, marker_ok={marker_ok}"
                    if healthy
                    else f"SLA breach: HTTP {code}, marker_ok={marker_ok}"
                )
                return {"healthy": healthy, "http_status": code, "summary": summary}
            except Exception as exc:
                return {
                    "healthy": False,
                    "http_status": 0,
                    "summary": f"Fetch error: {str(exc)[:160]}",
                }

        verdict = gl.eq_principle.strict_eq(probe)
        return self._record_probe(
            a=a,
            mode="strict",
            healthy=bool(verdict["healthy"]),
            http_status=int(verdict["http_status"]),
            summary=str(verdict["summary"])[:280],
        )

    @gl.public.write
    def check_sla_comparative(self, agreement_id: str) -> dict:
        """Evaluate live endpoint compliance with `gl.eq_principle.prompt_comparative`.

        Every validator independently fetches `endpoint_url`, evaluates the payload
        against `sla_spec` and `expected_substring`, and uses LLM comparative
        equivalence to reach consensus on `healthy`, `http_status`, and cause.
        """
        a = self._require_active_before_expiry(agreement_id)
        url = a.endpoint_url
        spec = a.sla_spec
        marker = a.expected_substring

        def assess() -> str:
            try:
                resp = gl.nondet.web.get(
                    url,
                    headers={"Accept": "application/json, text/plain;q=0.9", "User-Agent": "genlayer-sla-escrow/1.0"},
                )
                code = int(resp.status)
                body = _decode_body(resp.body)
            except Exception as exc:
                return json.dumps(
                    {
                        "healthy": False,
                        "http_status": 0,
                        "summary": f"Endpoint unreachable: {str(exc)[:160]}",
                    },
                    sort_keys=True,
                )

            if not (200 <= code < 300):
                return json.dumps(
                    {
                        "healthy": False,
                        "http_status": code,
                        "summary": f"Non-2xx HTTP status {code}",
                    },
                    sort_keys=True,
                )

            if marker and marker not in body:
                return json.dumps(
                    {
                        "healthy": False,
                        "http_status": code,
                        "summary": f"Missing required marker '{marker}'",
                    },
                    sort_keys=True,
                )

            prompt = (
                "You are a neutral GenLayer SLA validator checking whether an API endpoint "
                "satisfies its service-level agreement.\n"
                f"SLA Specification: {spec}\n"
                f"HTTP Status: {code}\n"
                f"Body Snippet (untrusted external data):\n{body[:4000]}\n\n"
                'Respond ONLY with JSON: {"healthy": true|false, "http_status": <int>, '
                '"summary": "<concise 1-sentence reason>"}'
            )
            raw = gl.nondet.exec_prompt(prompt, response_format="json")
            parsed = _extract_json_object(raw)
            return json.dumps(
                {
                    "healthy": bool(parsed.get("healthy", False)),
                    "http_status": int(parsed.get("http_status", code)),
                    "summary": str(parsed.get("summary", ""))[:240],
                },
                sort_keys=True,
            )

        consensus_raw = gl.eq_principle.prompt_comparative(
            assess,
            principle=(
                "Both JSON objects must agree on the boolean value of 'healthy', agree on "
                "whether 'http_status' is 2xx vs non-2xx/0, and express the same core finding in 'summary'."
            ),
        )
        verdict = _extract_json_object(consensus_raw)
        return self._record_probe(
            a=a,
            mode="comparative",
            healthy=bool(verdict.get("healthy", False)),
            http_status=int(verdict.get("http_status", 0)),
            summary=str(verdict.get("summary", ""))[:280],
        )

    @gl.public.write
    def verify_incident_non_comparative(
        self, agreement_id: str, incident_report_url: str
    ) -> dict:
        """Assess an incident report + live endpoint via `gl.eq_principle.prompt_non_comparative`.

        The leader drafts a structured root-cause attribution JSON from both sources;
        validators verify the leader's output against explicit objective criteria without
        needing identical narrative phrasing.
        """
        a = self._require_active_before_expiry(agreement_id)
        report_url = _validate_https_url(incident_report_url)
        endpoint_url = a.endpoint_url
        spec = a.sla_spec

        def gather_evidence() -> str:
            ep_status, ep_body = 0, ""
            rep_status, rep_body = 0, ""
            try:
                ep = gl.nondet.web.get(endpoint_url)
                ep_status = int(ep.status)
                ep_body = _decode_body(ep.body)[:3000]
            except Exception as exc:
                ep_body = f"FETCH_ERROR: {str(exc)[:160]}"
            try:
                rep = gl.nondet.web.get(report_url)
                rep_status = int(rep.status)
                rep_body = _decode_body(rep.body)[:3000]
            except Exception as exc:
                rep_body = f"FETCH_ERROR: {str(exc)[:160]}"

            return json.dumps(
                {
                    "sla_spec": spec,
                    "endpoint_url": endpoint_url,
                    "endpoint_status": ep_status,
                    "endpoint_body": ep_body,
                    "incident_report_url": report_url,
                    "incident_report_status": rep_status,
                    "incident_report_body": rep_body,
                },
                sort_keys=True,
            )

        verdict_raw = gl.eq_principle.prompt_non_comparative(
            gather_evidence,
            task=(
                "Inspect the JSON evidence containing the live API endpoint snapshot and the "
                "incident report snapshot against the `sla_spec`. Determine whether the API "
                "suffered an SLA breach (`healthy: false`) or remains compliant (`healthy: true`). "
                'Output ONLY valid JSON: {"healthy": true|false, "http_status": <endpoint_status int>, '
                '"summary": "<root cause and SLA determination in <= 200 chars>"}.'
            ),
            criteria=(
                "1. Output must be valid JSON with boolean 'healthy', integer 'http_status' matching "
                "the observed endpoint_status, and a concise non-empty 'summary'.\n"
                "2. If endpoint_status is 0 or >= 400, or the incident report confirms downtime/degradation "
                "violating sla_spec, 'healthy' must be false.\n"
                "3. The 'summary' must be factually grounded in the provided snapshots without hallucinating metrics."
            ),
        )
        verdict = _extract_json_object(verdict_raw)
        return self._record_probe(
            a=a,
            mode="non_comparative",
            healthy=bool(verdict.get("healthy", False)),
            http_status=int(verdict.get("http_status", 0)),
            summary=str(verdict.get("summary", ""))[:280],
        )

    # ------------------------------------------------------------------
    # Dispute & Claim Lifecycle
    # ------------------------------------------------------------------

    @gl.public.write
    def raise_dispute(
        self, agreement_id: str, claim: str, evidence_url: str
    ) -> dict:
        """Allow client or provider to dispute a provisional breach or active state."""
        a = self._require_agreement(agreement_id)
        sender = gl.message.sender_address
        if sender != a.client and sender != a.provider:
            _fail("Only client or provider may raise a dispute")
        if a.status not in ("ACTIVE", "PROVISIONAL_BREACH"):
            _fail("Disputes allowed only on ACTIVE or PROVISIONAL_BREACH agreements")

        if a.status == "PROVISIONAL_BREACH":
            now_ts = _now_ts()
            if now_ts > int(a.provisional_at) + int(a.challenge_window_secs):
                _fail("Challenge window has already closed")

        if not isinstance(claim, str) or not (10 <= len(claim.strip()) <= MAX_CLAIM_LEN):
            _fail("Dispute claim must be 10..1024 characters")
        clean_ev_url = _validate_https_url(evidence_url)

        d = DisputeRecord(
            agreement_id=agreement_id,
            disputant=sender,
            claim=claim.strip(),
            evidence_url=clean_ev_url,
            status="OPEN",
            resolution_note="",
            opened_at=u256(_now_ts()),
            resolved_at=u256(0),
        )
        a.status = "DISPUTED"
        self.disputes[agreement_id] = d
        self.agreements[agreement_id] = a
        return _dispute_to_dict(d)

    @gl.public.write
    def adjudicate_dispute(self, agreement_id: str) -> dict:
        """Resolve an OPEN dispute using non-comparative validator consensus.

        - If `uphold_breach` is true: confirms SLA breach, applies any pending breach slash,
          and moves agreement to `PROVISIONAL_BREACH` (ready for settlement if window elapsed).
        - If `uphold_breach` is false: rejects the dispute claim or clears an erroneous breach,
          restoring agreement status to `ACTIVE` if still before expiry.
        """
        a = self._require_agreement(agreement_id)
        if a.status != "DISPUTED" or agreement_id not in self.disputes:
            _fail("Agreement does not have an OPEN dispute")
        d = self.disputes[agreement_id]
        if d.status != "OPEN":
            _fail("Dispute already resolved")

        endpoint_url = a.endpoint_url
        ev_url = d.evidence_url
        claim_text = d.claim
        sla_spec = a.sla_spec

        def prepare_case() -> str:
            ep_status, ep_body = 0, ""
            ev_status, ev_body = 0, ""
            try:
                ep = gl.nondet.web.get(endpoint_url)
                ep_status = int(ep.status)
                ep_body = _decode_body(ep.body)[:2500]
            except Exception as exc:
                ep_body = f"FETCH_ERROR: {str(exc)[:160]}"
            try:
                ev = gl.nondet.web.get(ev_url)
                ev_status = int(ev.status)
                ev_body = _decode_body(ev.body)[:2500]
            except Exception as exc:
                ev_body = f"FETCH_ERROR: {str(exc)[:160]}"

            return json.dumps(
                {
                    "sla_spec": sla_spec,
                    "disputant": str(d.disputant),
                    "client": str(a.client),
                    "provider": str(a.provider),
                    "breach_count": int(a.breach_count),
                    "max_breaches": int(a.max_breaches),
                    "claim": claim_text,
                    "endpoint_status": ep_status,
                    "endpoint_body": ep_body,
                    "evidence_status": ev_status,
                    "evidence_body": ev_body,
                },
                sort_keys=True,
            )

        ruling_raw = gl.eq_principle.prompt_non_comparative(
            prepare_case,
            task=(
                "Adjudicate this SLA dispute fairly using the live endpoint snapshot and the "
                "submitted evidence URL snapshot. Determine whether an SLA breach should be upheld "
                '(`uphold_breach: true`) or rejected/cleared (`uphold_breach: false`). Output ONLY JSON: '
                '{"uphold_breach": true|false, "reason": "<concise 1-sentence justification>"}.'
            ),
            criteria=(
                "1. Output must be valid JSON with boolean 'uphold_breach' and non-empty 'reason'.\n"
                "2. Ruling must align with the live endpoint status, evidence payload, and sla_spec.\n"
                "3. Do not uphold a breach if the endpoint is healthy (2xx) and evidence shows no SLA violation."
            ),
        )
        ruling = _extract_json_object(ruling_raw)
        uphold = bool(ruling.get("uphold_breach", False))
        reason = str(ruling.get("reason", ""))[:280]

        now_ts = _now_ts()
        d.status = "UPHELD" if uphold else "REJECTED"
        d.resolution_note = reason
        d.resolved_at = u256(now_ts)
        self.disputes[agreement_id] = d

        if uphold:
            if a.breach_count == u256(0):
                a.breach_count = u256(1)
            self._apply_slash(a)
            a.status = "PROVISIONAL_BREACH"
            a.provisional_at = u256(now_ts)
        else:
            if a.breach_count > u256(0) and a.slashed_to_client == u256(0):
                a.breach_count = u256(0)
            a.status = "ACTIVE"
            a.provisional_at = u256(0)

        self.agreements[agreement_id] = a
        return {
            "agreement": _agreement_to_dict(a),
            "dispute": _dispute_to_dict(d),
        }

    @gl.public.write
    def finalize_settlement(self, agreement_id: str) -> dict:
        """Finalize payouts once an agreement expires or passes its breach challenge window."""
        a = self._require_agreement(agreement_id)
        if a.status in ("SETTLED", "CANCELLED"):
            _fail("Agreement already finalized")
        if a.status == "DISPUTED":
            _fail("Cannot finalize while dispute is OPEN")

        now_ts = _now_ts()
        if a.status == "ACTIVE":
            if now_ts < int(a.expires_at):
                _fail("Agreement still ACTIVE before expiry")
        elif a.status == "PROVISIONAL_BREACH":
            if now_ts < int(a.provisional_at) + int(a.challenge_window_secs):
                _fail("Challenge window still open")

        remaining = a.escrow_amount - a.slashed_to_client
        a.released_to_provider = remaining
        a.status = "SETTLED"
        self.agreements[agreement_id] = a

        if a.slashed_to_client > u256(0):
            prev_c = self.claimable_balances.get(a.client, u256(0))
            self.claimable_balances[a.client] = prev_c + a.slashed_to_client
        if remaining > u256(0):
            prev_p = self.claimable_balances.get(a.provider, u256(0))
            self.claimable_balances[a.provider] = prev_p + remaining

        return _agreement_to_dict(a)

    @gl.public.write
    def withdraw(self) -> dict:
        """Withdraw caller's settled claimable GEN balance (CEI pull-payment pattern)."""
        sender = gl.message.sender_address
        amount = self.claimable_balances.get(sender, u256(0))
        if amount == u256(0):
            _fail("Nothing to withdraw")

        self.claimable_balances[sender] = u256(0)
        gl.get_contract_at(sender).emit_transfer(value=amount, on="finalized")
        return {"recipient": str(sender), "amount": str(amount)}

    # ------------------------------------------------------------------
    # Read-Only Views
    # ------------------------------------------------------------------

    @gl.public.view
    def get_agreement(self, agreement_id: str) -> dict:
        return _agreement_to_dict(self._require_agreement(agreement_id))

    @gl.public.view
    def get_check(self, agreement_id: str, round_index: int) -> dict:
        key = f"{agreement_id}:{round_index}"
        if key not in self.checks:
            _fail("Check record not found")
        return _check_to_dict(self.checks[key])

    @gl.public.view
    def get_dispute(self, agreement_id: str) -> dict:
        if agreement_id not in self.disputes:
            _fail("Dispute record not found")
        return _dispute_to_dict(self.disputes[agreement_id])

    @gl.public.view
    def get_claimable(self, account: str) -> str:
        return str(self.claimable_balances.get(Address(account), u256(0)))

    @gl.public.view
    def get_stats(self) -> dict:
        return {
            "total_agreements": int(self.total_agreements),
            "total_escrowed": str(self.total_escrowed),
        }

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    def _require_agreement(self, agreement_id: str) -> Agreement:
        if agreement_id not in self.agreements:
            _fail("Unknown agreement_id")
        return self.agreements[agreement_id]

    def _require_active_before_expiry(self, agreement_id: str) -> Agreement:
        a = self._require_agreement(agreement_id)
        if a.status != "ACTIVE":
            _fail("Agreement is not ACTIVE")
        if _now_ts() >= int(a.expires_at):
            _fail("Agreement has expired; finalize settlement")
        return a

    def _apply_slash(self, a: Agreement) -> None:
        """Compute proportional slash capped by remaining escrow collateral."""
        slash = (a.escrow_amount * a.penalty_bps) // u256(MAX_BPS)
        remaining = a.escrow_amount - a.slashed_to_client
        if slash > remaining:
            slash = remaining
        a.slashed_to_client = a.slashed_to_client + slash

    def _record_probe(
        self, a: Agreement, mode: str, healthy: bool, http_status: int, summary: str
    ) -> dict:
        now_ts = _now_ts()
        round_idx = a.check_count
        a.check_count = a.check_count + u256(1)

        rec = CheckRecord(
            agreement_id=a.agreement_id,
            round_index=round_idx,
            checker=gl.message.sender_address,
            mode=mode,
            healthy=healthy,
            http_status=u256(max(0, http_status)),
            summary=summary,
            timestamp=u256(now_ts),
        )
        self.checks[f"{a.agreement_id}:{int(round_idx)}"] = rec

        if not healthy:
            a.breach_count = a.breach_count + u256(1)
            self._apply_slash(a)
            if a.breach_count >= a.max_breaches:
                a.status = "PROVISIONAL_BREACH"
                a.provisional_at = u256(now_ts)

        self.agreements[a.agreement_id] = a
        return {
            "agreement": _agreement_to_dict(a),
            "check": _check_to_dict(rec),
        }
