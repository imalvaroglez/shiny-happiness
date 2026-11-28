"""Tests del motor de reconciliación PDF ↔ bundle.

Cada test fabrica un bundle sintético schema 15 (patrón del manifest con
contentHashes, como tests/finanzas/conftest.py) + evidencia *.statement.json +
checkpoints, y ejecuta la CLI real (`python3 -I tools/reconcile/reconcile.py`).
Nada de datos reales: todo es inventado aquí.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RECONCILE = REPO / "tools" / "reconcile" / "reconcile.py"
NOW_ISO = "2026-11-28T00:00:00Z"
MIFEL = {"id": "MIFF0000-0000-0000-0000-000000000004", "type": "checking",
         "institution": "MIFEL", "nickname": "Evoluciona",
         "currency": "MXN", "lastModifiedAt": NOW_ISO}

PLAT = {"id": "98635015-0000-0000-0000-000000000001", "type": "creditCard",
        "institution": "American Express Mexico", "nickname": "The Platinum Credit Card",
        "currency": "MXN", "lastModifiedAt": NOW_ISO}
GOLD = {"id": "9E7E530F-0000-0000-0000-000000000002", "type": "creditCard",
        "institution": "American Express", "nickname": "The Gold Card",
        "currency": "MXN", "lastModifiedAt": NOW_ISO}
BANK = {"id": "BBBBBBBB-0000-0000-0000-000000000003", "type": "checking",
        "institution": "Banamex", "nickname": "Priority",
        "currency": "MXN", "lastModifiedAt": NOW_ISO}


def tx(tx_id: str, account: dict, amount: str, posted: str, desc: str, **extra) -> dict:
    row = {"id": tx_id, "accountId": account["id"], "amount": amount,
           "postedAt": posted, "descriptionRaw": desc, "merchantNormalized": desc,
           "deletedAt": None, "isDuplicate": False, "isTransfer": False,
           "lastModifiedAt": NOW_ISO}
    row.update(extra)
    return row


def build_bundle(path: Path, transactions: list[dict],
                 accounts: list[dict] | None = None) -> Path:
    """Bundle sintético schema 15 con manifest estilo app (contentHashes/modelCounts)."""
    accounts = accounts if accounts is not None else [PLAT, GOLD, BANK]
    models: dict[str, list] = {
        "Account": accounts,
        "Transaction": transactions,
        "Category": [], "CategoryRule": [], "Statement": [], "InstallmentPlan": [],
        "PendingImport": [], "SignRecoveryHint": [], "StockPosition": [],
        "HouseholdPartnerIncomeEstimate": [], "SettlementDueDateOverride": [],
        "AccountBalanceSnapshot": [], "PromotionOverrides": [],
        "SpendRequirement": [{"schemaVersion": 1, "updatedAt": NOW_ISO, "requirements": []}],
        "PromotionLedger": [{"schemaVersion": 1, "updatedAt": NOW_ISO,
                             "promotions": [], "attributions": []}],
        "CategoryCustomization": [{"schemaVersion": 1, "updatedAt": NOW_ISO, "entries": []}],
        "PropertyLedger": [], "TransactionLink": [],
    }
    models_dir = path / "models"
    models_dir.mkdir(parents=True)
    hashes, counts = {}, {}
    for name, rows in models.items():
        data = json.dumps(rows, ensure_ascii=False, indent=2, sort_keys=True).encode()
        (models_dir / f"{name}.json").write_bytes(data)
        hashes[name] = hashlib.sha256(data).hexdigest()
        counts[name] = len(rows)
    (path / "manifest.json").write_text(
        json.dumps({"schemaVersion": 15, "appVersion": "test", "createdAt": NOW_ISO,
                    "contentHashes": hashes, "modelCounts": counts},
                   ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8")
    return path


def stmt_json(slug: str, account: str, start: str, end: str, rows: list[dict],
              payments: list[dict] | None = None,
              summary: dict | None = None) -> dict:
    return {
        "slug": slug, "account": account, "periodStart": start, "periodEnd": end,
        "dueDate": end,
        "source": {"file": f"/fake/{slug}.pdf", "pages": [1]},
        "summary": summary or {"opening": "0.00", "paymentsAndCredits": "0.00",
                               "newCharges": "0.00", "closing": "0.00"},
        "payments": payments or [],
        "sections": [{"section": "national", "page": 1, "rows": rows}],
    }


def build_evidence(path: Path, statements: list[dict]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for s in statements:
        (path / f"{s['slug']}.statement.json").write_text(
            json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def build_checkpoints(path: Path, entries: dict[str, dict]) -> Path:
    path.write_text(json.dumps(
        {"meta": {"name": "test", "generatedAt": "2026-11-28"},
         "statements": [{"slug": slug, "account": "x", "checkpoints": cp}
                        for slug, cp in entries.items()]}, indent=2), encoding="utf-8")
    return path


def run_cli(tmp_path: Path, txs: list[dict], statements: list[dict],
            checkpoints: dict[str, dict] | None = None, payments_audit: bool = False,
            accounts: list[dict] | None = None) -> tuple[int, dict, str]:
    bundle = build_bundle(tmp_path / "synthetic.ftbackup", txs, accounts)
    evidence = build_evidence(tmp_path / "evidence", statements)
    cps = build_checkpoints(tmp_path / "checkpoints.json", checkpoints or {})
    out = tmp_path / "out"
    cmd = [sys.executable, "-I", str(RECONCILE),
           "--bundle", str(bundle), "--evidence", str(evidence),
           "--checkpoints", str(cps), "--out", str(out)]
    if payments_audit:
        cmd.append("--payments-audit")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"CLI falló ({proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    diff = json.loads((out / "reconciliation-diff.json").read_text(encoding="utf-8"))
    return proc.returncode, diff, (out / "reconciliation-tables.md").read_text(encoding="utf-8")


def classes(diff: dict, slug: str) -> list[dict]:
    return next(s for s in diff["statements"] if s["slug"] == slug)["findings"]


# ---------------------------------------------------------------------------
# Casos
# ---------------------------------------------------------------------------

def test_match_1a1_feliz_y_determinismo(tmp_path):
    """1:1 exacto + fila de fin de ciclo capturada al día siguiente (Δd=1)."""
    statements = [
        stmt_json("plat-a", "platinum", "2026-08-12", "2026-09-11", [
            {"date": "2026-09-05", "description": "MERCADOPAGO*LUKASUSHI", "amount": "-145.00"},
            {"date": "2026-09-11", "description": "OXXO MEXICO MX", "amount": "-49.50"},
        ]),
        stmt_json("plat-b", "platinum", "2026-09-12", "2026-10-11", []),
    ]
    txs = [
        tx("AAAABBBB-0000", PLAT, "-145.00", "2026-09-05T06:00:00Z", "MERCADOPAGO*LUKASUSHI"),
        # capturada el 12-sep: cae en la ventana del ciclo B pero la fila es del A
        tx("CCCCDDDD-0000", PLAT, "-49.50", "2026-09-12T06:00:00Z", "OXXO MEXICO MX"),
    ]
    rc, diff, _ = run_cli(tmp_path, txs, statements)
    assert rc == 0
    fa = classes(diff, "plat-a")
    by_desc = {f["pdf"]["description"]: f for f in fa}
    assert by_desc["MERCADOPAGO*LUKASUSHI"]["class"] == "match"
    assert by_desc["MERCADOPAGO*LUKASUSHI"]["delta_days"] == 0
    assert by_desc["OXXO MEXICO MX"]["class"] == "date_offset"
    assert by_desc["OXXO MEXICO MX"]["delta_days"] == 1
    assert by_desc["OXXO MEXICO MX"]["txs"][0]["id"] == "CCCCDDDD"
    # nada colgando en el ciclo B
    assert diff["statements"][1]["counts"].get("bundle_only", 0) == 0

    # determinismo: misma entrada → bytes idénticos
    out2 = tmp_path / "again"
    out1 = tmp_path / "out"
    cmd = [sys.executable, "-I", str(RECONCILE),
           "--bundle", str(tmp_path / "synthetic.ftbackup"),
           "--evidence", str(tmp_path / "evidence"),
           "--checkpoints", str(tmp_path / "checkpoints.json"),
           "--out", str(out2)]
    subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert (out1 / "reconciliation-diff.json").read_bytes() == \
        (out2 / "reconciliation-diff.json").read_bytes()
    assert (out1 / "reconciliation-tables.md").read_bytes() == \
        (out2 / "reconciliation-tables.md").read_bytes()


def test_aggregate_4_cuotas_a_1_fila(tmp_path):
    """4 cuotas Amazon en la app → 1 fila 'AMAZON MSI' del PDF."""
    statements = [stmt_json("plat-a", "platinum", "2026-10-12", "2026-11-11", [
        {"date": "2026-10-12", "description": "AMAZON MX MSI MKT*AMAZO CARGO 01 DE 04",
         "amount": "-1333.56", "msi": {"plan": "amazon-5334.24", "n": 1, "of": 4}},
    ])]
    txs = [tx(f"AGG{i}AAAA-0000", PLAT, "-333.39",
              f"2026-10-1{2 + i}T06:00:00Z", "Amazon MSI") for i in range(4)]
    rc, diff, _ = run_cli(tmp_path, txs, statements)
    assert rc == 0
    f = classes(diff, "plat-a")[0]
    assert f["class"] == "match_aggregate"
    assert len(f["txs"]) == 4
    assert f["delta_amount"] == "0.00"
    assert {t["id"] for t in f["txs"]} == {f"AGG{i}AAAA" for i in range(4)}


def test_split_1_compra_a_2_filas(tmp_path):
    """1 compra ML en la app → 2 filas del PDF (splits por destinatario)."""
    statements = [stmt_json("plat-a", "platinum", "2026-10-12", "2026-11-11", [
        {"date": "2026-10-14", "description": "MERCADOLIBRE SPLIT A", "amount": "-120.00"},
        {"date": "2026-10-14", "description": "MERCADOLIBRE SPLIT B", "amount": "-80.00"},
    ])]
    txs = [tx("SPLI0001-0000", PLAT, "-200.00", "2026-10-14T06:00:00Z", "MERCADO LIBRE")]
    rc, diff, _ = run_cli(tmp_path, txs, statements)
    assert rc == 0
    fs = classes(diff, "plat-a")
    assert all(f["class"] == "match_split" for f in fs)
    assert all(f["txs"][0]["id"] == "SPLI0001" for f in fs)


def test_amount_mismatch_mismo_comercio_monto_distinto(tmp_path):
    statements = [stmt_json("plat-a", "platinum", "2026-10-12", "2026-11-11", [
        {"date": "2026-10-15", "description": "OXXO MEXICO MX", "amount": "-100.00"},
    ])]
    txs = [tx("MISM0001-0000", PLAT, "-105.00", "2026-10-15T06:00:00Z", "OXXO MEXICO MX")]
    rc, diff, _ = run_cli(tmp_path, txs, statements)
    assert rc == 0
    f = classes(diff, "plat-a")[0]
    assert f["class"] == "amount_mismatch"
    assert f["delta_amount"] == "5.00"  # Δmonto = |tx app| − |fila PDF|
    assert f["txs"][0]["id"] == "MISM0001"
    # y NO debe además listarse como bundle_only (está reclamada por la fila)
    assert diff["statements"][0]["counts"].get("bundle_only", 0) == 0


def test_pdf_only_fila_sin_contraparte(tmp_path):
    statements = [stmt_json("gold-a", "gold", "2026-10-28", "2026-11-27", [
        {"date": "2026-11-13", "description": "LA PERLA THE CHEESECAKE ZAPOPAN", "amount": "-936.10"},
    ])]
    rc, diff, md = run_cli(tmp_path, [], statements)
    assert rc == 0
    f = classes(diff, "gold-a")[0]
    assert f["class"] == "pdf_only"
    assert f["txs"] == []
    assert "pdf_only" in md


def test_bundle_only_atribuido_al_ciclo_siguiente(tmp_path):
    """Tx capturada justo después del cierre pertenece al ciclo SIGUIENTE
    (off-by-one de ventana), no al ciclo cuyo periodEnd acaba de pasar."""
    statements = [
        stmt_json("plat-a", "platinum", "2026-08-12", "2026-09-11", [
            {"date": "2026-09-05", "description": "MERCADOPAGO*LUKASUSHI", "amount": "-145.00"},
        ]),
        stmt_json("plat-b", "platinum", "2026-09-12", "2026-10-11", []),
    ]
    txs = [
        tx("AAAABBBB-0000", PLAT, "-145.00", "2026-09-05T06:00:00Z", "MERCADOPAGO*LUKASUSHI"),
        tx("ORPH0001-0000", PLAT, "-77.00", "2026-09-13T06:00:00Z", "SIN FILA PDF"),
    ]
    rc, diff, _ = run_cli(tmp_path, txs, statements)
    assert rc == 0
    by_slug = {s["slug"]: s for s in diff["statements"]}
    assert [t["id"] for t in by_slug["plat-b"]["bundle_only"]] == ["ORPH0001"]
    assert by_slug["plat-b"]["counts"]["bundle_only"] == 1
    assert by_slug["plat-a"]["counts"].get("bundle_only", 0) == 0


def test_payments_audit_cadena_dos_piernas_y_doble_salida(tmp_path):
    """Cadena funding→banco→tarjeta (±2d) + pago sin match + doble salida."""
    statements = [
        stmt_json("plat-a", "platinum", "2026-10-12", "2026-11-11", [
            {"date": "2026-10-20", "description": "SAMS PALOMAR", "amount": "-50.00"},
        ], payments=[
            {"date": "2026-11-03", "amount": "47766.68", "label": "GRACIAS POR SU PAGO EN LINEA CR"},
            {"date": "2026-11-10", "amount": "999.99", "label": "PAGO FANTASMA"},
        ]),
    ]
    txs = [
        tx("TXXX0001-0000", PLAT, "-50.00", "2026-10-20T06:00:00Z", "SAMS PALOMAR"),
        # funding: sale de MIFEL… entra a Banamex
        tx("FUND0001-0000", MIFEL, "-47766.68", "2026-11-02T06:00:00Z", "Transfer",
           isTransfer=True, transferGroupID="G1"),
        tx("FUND0002-0000", BANK, "47766.68", "2026-11-02T06:00:00Z", "Transfer",
           isTransfer=True, transferGroupID="G1"),
        # banco → tarjeta
        tx("BANK0001-0000", BANK, "-47766.68", "2026-11-03T06:00:00Z", "Transfer",
           isTransfer=True, transferGroupID="G2"),
        tx("CARD0001-0000", PLAT, "47766.68", "2026-11-04T06:00:00Z", "Transfer",
           isTransfer=True, transferGroupID="G2"),
        # doble salida sospechosa del mismo monto en Banamex ±2d
        tx("DOUB0001-0000", BANK, "-500.00", "2026-11-05T06:00:00Z", "SPEI"),
        tx("DOUB0002-0000", BANK, "-500.00", "2026-11-06T06:00:00Z", "SPEI"),
    ]
    accounts = [PLAT, GOLD, BANK, MIFEL]
    rc, diff, md = run_cli(tmp_path, txs, statements, payments_audit=True, accounts=accounts)
    assert rc == 0
    chains = {c["payment_amount"]: c for c in diff["payments_audit"]["chains"]}
    c1 = chains["47766.68"]
    assert c1["status"] == "cadena_completa"
    roles = [leg["role"] for leg in c1["chain"]]
    assert roles.count("banco") == 1 and roles.count("tarjeta") == 1
    assert "funding" in roles
    assert chains["999.99"]["status"] == "sin_match_bancario"
    doubles = diff["payments_audit"]["double_exits"]
    assert any(set(d["ids"]) == {"DOUB0001", "DOUB0002"} for d in doubles)
    assert "doble_salida_posible" in md


def test_ambiguous_dos_filas_identicas(tmp_path):
    """Dos filas PDF idénticas reclaman la misma tx → ambiguous con ambas."""
    statements = [stmt_json("gold-a", "gold", "2026-09-28", "2026-10-27", [
        {"date": "2026-10-15", "description": "WALMART CASHI VENTA EN", "amount": "-15.00"},
        {"date": "2026-10-15", "description": "WALMART CASHI VENTA EN", "amount": "-15.00"},
    ])]
    txs = [tx("AMBI0001-0000", GOLD, "-15.00", "2026-10-15T06:00:00Z", "WALMART CASHI VENTA EN")]
    rc, diff, _ = run_cli(tmp_path, txs, statements)
    assert rc == 0
    s = next(s for s in diff["statements"] if s["slug"] == "gold-a")
    fs = classes(diff, "gold-a")
    assert all(f["class"] == "ambiguous" for f in fs)
    assert len(fs) == 2  # ambas filas reportadas
    assert len(s["ambiguous_txs"]) == 1
    assert s["ambiguous_txs"][0]["id"] == "AMBI0001"
    # y no queda como bundle_only: está reclamada (ambiguamente)
    assert s["counts"].get("bundle_only", 0) == 0


def test_statement_field_mismatch_contra_checkpoint(tmp_path):
    """summary del statement ≠ checkpoints.json → statement_field_mismatch."""
    statements = [stmt_json("plat-a", "platinum", "2026-10-12", "2026-11-11", [
        {"date": "2026-10-20", "description": "SAMS PALOMAR", "amount": "-50.00"},
    ], summary={"opening": "47766.68", "paymentsAndCredits": "52293.13",
                "newCharges": "47626.00", "closing": "43099.55"})]
    checkpoints = {"plat-a": {"openingBilledBalance": "47766.68",
                              "paymentsAndCredits": "52293.13",
                              "newBilledCharges": "47626.00",
                              "closingBilledBalance": "43099.55"}}
    txs = [tx("AAAABBBB-0000", PLAT, "-50.00", "2026-10-20T06:00:00Z", "SAMS PALOMAR")]
    # caso igual: sin hallazgos
    _, diff, _ = run_cli(tmp_path / "ok", txs, statements, checkpoints)
    assert diff["statements"][0]["field_mismatches"] == []
    assert diff["statements"][0]["checkpoint_residual"]["residual"] == "-47576.00"
    # caso distinto: closing diverge
    checkpoints["plat-a"]["closingBilledBalance"] = "43099.54"
    _, diff, _ = run_cli(tmp_path / "bad", txs, statements, checkpoints)
    mm = [m for m in diff["statements"][0]["field_mismatches"] if m["field"] == "closing"]
    assert mm and mm[0]["delta"] == "0.01"


def test_solo_lectura_del_bundle_y_exit_2(tmp_path):
    """El bundle no se toca; rutas inexistentes → exit 2."""
    statements = [stmt_json("plat-a", "platinum", "2026-10-12", "2026-11-11", [
        {"date": "2026-10-20", "description": "SAMS PALOMAR", "amount": "-50.00"},
    ])]
    txs = [tx("AAAABBBB-0000", PLAT, "-50.00", "2026-10-20T06:00:00Z", "SAMS PALOMAR")]
    run_cli(tmp_path, txs, statements)
    bundle = tmp_path / "synthetic.ftbackup"
    before = {p: p.stat().st_mtime_ns for p in bundle.rglob("*")}
    proc = subprocess.run(
        [sys.executable, "-I", str(RECONCILE), "--bundle", str(bundle / "noexiste"),
         "--evidence", str(tmp_path / "evidence"),
         "--checkpoints", str(tmp_path / "checkpoints.json"),
         "--out", str(tmp_path / "out2")], capture_output=True, text=True)
    assert proc.returncode == 2
    assert {p: p.stat().st_mtime_ns for p in bundle.rglob("*")} == before
