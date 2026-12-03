"""Immutable owner-source and atomic replay-ledger doubles for delivery tests."""
from copy import deepcopy
from datetime import timedelta
import uuid

from agentic.canonical import fingerprint, sha256, timestamp
from agentic import ValidationError


class DeliveryAuthority:
    def __init__(self, config, now):
        self.config = deepcopy(config)
        self.now = now
        self.records, self.sources, self.ledger = {}, {}, {}

    def authorize(self, contract, reference, role, identity, terminal):
        subject = {"contract_hash": fingerprint("contract", contract), "delivery_path": contract["delivery_path"],
                   "role": role, "identity": identity, "record": deepcopy(reference), "terminal": deepcopy(terminal)}
        nonce = str(uuid.uuid4())
        request = {"format": "awf-delivery-authorization-1", "request_id": nonce, "subject": subject,
                   "configuration_sha256": fingerprint("delivery_configuration", self.config),
                   "created_at": self.now,
                   "expires_at": (timestamp(self.now) + timedelta(seconds=300)).isoformat().replace("+00:00", "Z")}
        body = "AWF1.2 AUTHORIZE_DELIVERY digest=" + fingerprint("delivery_authorization_request", request)
        comment = 1000 + len(self.sources)
        source = {"channel": "github_pr_comment", "event_id": str(uuid.uuid4()), "comment_id": comment,
                  "pr_number": 7, "actor_login": "owner", "deleted": False,
                  "authentication_evidence": ["urn:awf:fixture:owner-source"],
                  "actor_id": self.config["merge_gate"]["trusted_owner_ids"][0],
                  "repository_id": self.config["github"]["repository_id"], "created_at": self.now,
                  "updated_at": self.now, "raw_body": body, "raw_body_sha256": sha256(body.encode())}
        self.sources[comment] = deepcopy(source)
        self.records[fingerprint("delivery_subject", subject)] = {"request": request, "source": source}

    def verify(self, source, request):
        if self.sources.get(source["comment_id"]) != source:
            raise ValidationError("UNVERIFIED: immutable source differs")
        return {"status": "VERIFIED", "source": deepcopy(source), "configuration_status": "ACCEPTED",
                "configuration_sha256": fingerprint("delivery_configuration", self.config), "trusted_now": self.now}

    def retain(self, nonce, digest):
        if nonce in self.ledger and self.ledger[nonce] != digest:
            return False
        self.ledger[nonce] = digest
        return True

    def context(self):
        return {"config": self.config, "now": self.now, "records": self.records,
                "verify_source": self.verify, "replay_ledger": self.retain}
