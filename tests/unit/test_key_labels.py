"""ADR-0036: the key-derivation labels outlive the product's old name."""

from __future__ import annotations

from nineskeepersre.adapters.crypto import vault
from nineskeepersre.adapters.crypto.signing import Ed25519ReportSigner


def test_key_derivation_labels_never_change() -> None:
    # The key id SupportAgent 0.x gave this master key and tenant.
    signer = Ed25519ReportSigner(master_key=bytes(range(32)), tenant_id="acme")
    assert signer.key_id == "cada15c6d9a3651b"
    # Another label would make every stored credential unreadable.
    assert vault._INFO == b"supportagent/credential-vault/v1"
