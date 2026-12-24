# Explicit R7 post-settlement display grouping

This standalone offline consumer accepts compatible externally produced,
completed numbered pilot receipts. This change does **not** add a producer,
wire receipt collection, pilot route, or ordinary review integration. The
synthetic contract tests are runnable without any producer. It is not a
production verdict, model inference, or review credit. First
independently verify the immutable receipt (including its original audit
seal). Supply the verified SHA-256, not a checksum returned by the model.

```bash
python -m code_forge.r7_postsettlement receipt.json \
  --receipt-sha256 <verified-receipt-sha256>
```

Without a separately reviewed attestation all native findings remain
individual, even if they share an anchor or description. To group only
confirmed findings whose **same cause, failure condition and repair obligation**
have been independently checked, the operator prepares an explicit mapping:

```json
{
  "schema": "r7-postsettlement-attestation-v1",
  "receipt_sha256": "<verified-receipt-sha256>",
  "reviewer": "<independent review identifier>",
  "members": [
    {
      "finding_id": "<exact native finding identity>",
      "root_identity": "<reviewed root identity>",
      "failure_condition": "<reviewed condition>",
      "repair_obligation": "<reviewed obligation>",
      "proof_sha256": "<reference to independently verified proof>"
    }
  ]
}
```

Repeat the member object for other verified equivalent findings; different
conditions/obligations must have distinct exact values. The independent
operator must verify the proof and review the mapping, then seal the exact
mapping bytes separately.

```bash
python -m code_forge.r7_postsettlement receipt.json \
  --receipt-sha256 <verified-receipt-sha256> \
  --attestation attest.json --attestation-sha256 <verified-attestation-sha256>
```

A digest pins bytes, not a claim's correctness or reviewer's identity.
The tool does not verify the external proof assertions; it is a trusted
operator projection, not an automated semantic deduplicator. Do not pass
untrusted model-generated attestations. It refuses mismatched receipt/map
digests, duplicate/malformed memberships, unbound or uncertain members,
and incomplete binding envelopes. A separately retained original receipt
is required to inspect original evidence or dispositions. The output is
JSON only, containing every native finding ID and all known original slot
references, response and slot hashes, work identities and original native
dispositions. Original verdict and no-credit status are unchanged.


Host INFRA diagnostic findings are never candidate groups or eligible
attestation members. They remain separate occurrences, including repeated
IDs, in original native index order; each has its source, disposition,
fingerprint and canonical original-record digest. Native finding count
still includes diagnostics; display counts do not. The complete receipt
remains the source of every occurrence, including its original details.
Missing numbered binding (even if INFRA diagnostics exist) refuses the
entire projection; it is not interpreted as an empty group. The role request
list must be nonempty and have unique attempt owners, even when all of its
explicit binding slot lists are empty. When physical_scopes is provided, its
completed review attempt inventory must match the binding owners exactly
(no missing, extra, failed, or repeated review scopes). When role_groups is present, the group plan must also
match the three named role bindings for each group. The resulting
role_inventory_status is consistent_claims_only; older exports without
physical_scopes have unknown inventory completeness. This is not a new
independent attestation of the producer's completeness.

## Reproduce the consumer contract

Run the synthetic fixture suite, including the actual CLI entrypoint:

    python -m pytest -q tests/test_r7_postsettlement.py

A compatible receipt identifies its numbered arm, completed wire status,
no-credit status, native terminal/verdict/findings, and every response slot
under numbered.role_requests[].binding, including the originating attempt ID.
Bound slots identify the exact native finding and work identity; unbound slots
remain unbound. A compatible receipt must already be independently verified.
### Original review response claims

The output separately reports review_slot_wire_status and
review_slot_wire_roles (one entry per binding owner). At the same review
attempt ID, compare the binding request_body_sha256 with entered_requests
and adopted_wire_responses request_sha256, and the role's actual_body_sha256
if supplied. Compare the role's actual_response_sha256 with
adopted_wire_responses.response_sha256 when supplied; these identify the
outer HTTP response, not the numbered JSON inside it.

Slot response_sha256 identifies the **inner numbered response**, not the
outer HTTP envelope. An independently verified export can include
adopted_wire_responses[].inner_response_sha256, the SHA-256 of the exact
decoded numbered response UTF-8 bytes, associated with that same adopted
attempt. Compare it with every slot's response_sha256 (bound or unbound)
and an optional binding.response_sha256, if supplied. Do not copy an
outer digest into the inner field or infer an inner digest from the slots.
The existing older export exposes only the outer digest; for that format
the original response link is unknown, even when the request matches.
The consumer does not collect or independently decode the wire body.

A supplied inconsistent or malformed digest, duplicate matching wire
record, inconsistent artifact ID when both are present, or explicitly
unsettled adoption refuses projection. A consistent role claim requires
the binding, entered and adopted request digests, adopted outer and inner
digests, affirmed settlement, and matching inner digest for every slot.
An explicit zero-slot list remains valid; without a binding inner digest
its response comparison is unknown. Missing records or digest links never
certify consistency. Any unknown role leaves the aggregate
review_slot_wire_status unknown. This value is independent of role_inventory_status
and candidate_receipts: neither a complete role inventory nor a matching
falsifier attempt proves the original review response's identity.

Invalid JSON (including float overflow and non-finite literals) and
malformed required input fields are rejected as GroupingError; the CLI
returns exit 2 without projected stdout.

### Candidate falsifier claims

The optional numbered.candidate_adjudication list has rows carrying
receipt_sha256, finding_id, work_identity, native_disposition, slots, and
producer wire_evidence_valid. A claimed valid wire receipt also references
actual_body_sha256, attempt_id, response_sha256, artifact_id and corroborating
entered_requests/adopted_wire_responses/physical_scopes in the same export.
Each row's digest covers canonical sorted JSON excluding receipt_sha256.
The consumer checks consistency against the original binding, disposition,
and completed/nonpartial wire records. A falsify physical scope can also
carry finding_id and work_identity, exported by the trusted operator from
the attempt's owning context. Both must match the bound candidate to report
wire_owner_status consistent_claims_only. Any supplied owner mismatch is
rejected; if either field is absent, wire_owner_status and the aggregate
candidate receipt status are unknown, even if all other wire hashes match.
A row with no affirmative wire claim has wire_owner_status not_claimed.
Do not infer owners from candidate rows or retrofit missing owners merely
to obtain a consistent status. Consistent claims do not establish independent transmission,
semantic truth, a base span read, or repair preservation. No credit is
awarded; a trusted operator still owns independent proof verification.
