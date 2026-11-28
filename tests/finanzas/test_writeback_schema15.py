"""writeback acepta bundles schema 15 (los actuales de la app 0.19).

WRITEBACK_SCHEMA dejó de duplicar {4..7} y ahora hereda load.SUPPORTED_SCHEMA:
reclasificar un bundle 15 debe funcionar y dejar un manifest que isValidBundle
valida (hashes/counts refrescados), preservando schemaVersion y sidecars.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import load
import writeback
from test_writeback_hashes import validate_bundle_like_app

from conftest import NOW


def test_apply_writeback_on_schema15_reclasifica_y_recomputa_manifest(
    bundle_v15: Path, tmp_path_factory
) -> None:
    ds = load.load_dataset(bundle_v15)
    assert ds["manifest"]["schemaVersion"] == 15

    out = writeback.apply_writeback(
        ds,
        changes=[{"id": "TX-MSI-1", "categoryId": "ELECTRONICS"}],
        output_dir=str(tmp_path_factory.mktemp("out")),
        now=NOW,
    )

    # el bundle generado valida igual que BackupArchive.isValidBundle
    ok, why = validate_bundle_like_app(out)
    assert ok, why

    txs = json.loads((out / "models" / "Transaction.json").read_text(encoding="utf-8"))
    row = next(t for t in txs if t["id"] == "TX-MSI-1")
    assert row["categoryId"] == "ELECTRONICS"
    assert row["lastModifiedAt"] == NOW.isoformat().replace("+00:00", "Z")

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schemaVersion"] == 15  # se preserva, no se inventa
    assert manifest["modelCounts"]["Transaction"] == 4
    assert manifest["contentHashes"]["Transaction"] == hashlib.sha256(
        (out / "models" / "Transaction.json").read_bytes()
    ).hexdigest()

    # los sidecars exigidos por isValidBundle en schema 15 viajan intactos
    assert json.loads((out / "models" / "TransactionLink.json").read_text(encoding="utf-8")) == []
    assert json.loads((out / "models" / "PropertyLedger.json").read_text(encoding="utf-8")) == []
