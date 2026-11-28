"""repair.py — reparaciones evidencia-gated sobre una COPIA del bundle.

Cubre: happy path por operación, abort cuando `before` diverge, amount con
statementId no-nil rechazado, isDuplicate true→false rechazado, create_anchor
idempotente, hashes/counts del manifest correctos tras repair, y verify_repairs
reportando applied/pending/diverged.
"""
from __future__ import annotations

import json
import shutil
import uuid as uuid_lib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import load
import pytest
import repair
from test_writeback_hashes import validate_bundle_like_app

from conftest import NOW_ISO, _finalize_manifest, _write_models

REPAIR_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
REPAIR_NOW_ISO = "2026-11-28T12:00:00Z"


def rep(rid: str, changes: list[dict], classification: str = "defecto demostrado",
        evidence: list | None = None) -> dict:
    return {"id": rid, "classification": classification,
            "evidence": evidence or ["diff manual vs statement 2026-09"], "changes": changes}


def ch(model: str, row_id: str, field: str, before, after) -> dict:
    return {"model": model, "id": row_id, "field": field, "before": before, "after": after}


def read_rows(bundle: Path, model: str) -> list[dict]:
    return json.loads((bundle / "models" / f"{model}.json").read_text(encoding="utf-8"))


def row_by_id(bundle: Path, model: str, row_id: str) -> dict:
    return next(r for r in read_rows(bundle, model) if r["id"] == row_id)


@pytest.fixture
def bundle_with_statement(tmp_path: Path, bundle: Path) -> Path:
    """Bundle sintético + Statement (periodo septiembre) y TX-NORMAL vinculada."""
    out = tmp_path / "synthetic-with-stmt.ftbackup"
    shutil.copytree(bundle, out)
    stmts = read_rows(out, "Statement")
    stmts.append({"id": "STMT-SEP", "accountId": "AMEX-PLATINUM",
                  "periodStart": "2026-09-01T06:00:00Z", "periodEnd": "2026-09-30T06:00:00Z",
                  "sourceFileHash": "hash-sep", "importedAt": NOW_ISO, "ocrUsed": False,
                  "lastModifiedAt": NOW_ISO})
    _write_models(out, {"Statement": stmts})
    txs = read_rows(out, "Transaction")
    next(t for t in txs if t["id"] == "TX-NORMAL")["statementId"] = "STMT-SEP"
    _write_models(out, {"Transaction": txs})
    _finalize_manifest(out)  # re-sella hashes/counts tras editar
    return out


@pytest.fixture
def bundle_with_snapshot(tmp_path: Path, bundle: Path) -> Path:
    """Bundle sintético + un AccountBalanceSnapshot manualAdjustment."""
    out = tmp_path / "synthetic-with-snap.ftbackup"
    shutil.copytree(bundle, out)
    snaps = [{"id": "SNAP-1", "accountId": "AMEX-PLATINUM", "date": "2026-09-01T00:00:00Z",
              "amount": -1500.5, "kind": "manualAdjustment", "note": "Saldo al día",
              "createdAt": NOW_ISO, "lastModifiedAt": NOW_ISO}]
    _write_models(out, {"AccountBalanceSnapshot": snaps})
    _finalize_manifest(out)
    return out


@pytest.fixture
def bundle_with_checking(tmp_path: Path, bundle: Path) -> Path:
    """Bundle sintético + cuenta checking (no liability) para probar signo del ancla."""
    out = tmp_path / "synthetic-with-checking.ftbackup"
    shutil.copytree(bundle, out)
    accounts = read_rows(out, "Account")
    accounts.append({"id": "BANK-CHECKING", "type": "checking", "nickname": "Nómina",
                     "institution": "Banco", "currency": "MXN", "includeInCashFlow": True,
                     "includeInRegularIncome": True, "lastModifiedAt": NOW_ISO})
    _write_models(out, {"Account": accounts})
    _finalize_manifest(out)
    return out


# ----------------------------------------------------------------- happy paths

def test_amount_repair_happy_path(bundle: Path, tmp_path_factory) -> None:
    ds = load.load_dataset(bundle)
    repairs = [rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")])]

    out = repair.apply_repairs(ds, repairs, output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW)

    row = row_by_id(out, "Transaction", "TX-MSI-1")
    assert Decimal(str(row["amount"])) == Decimal("-10018.39")
    assert row["lastModifiedAt"] == REPAIR_NOW_ISO  # bump para mergeKeepingNewer
    # filas no tocadas quedan intactas
    assert row_by_id(out, "Transaction", "TX-NORMAL")["lastModifiedAt"] == NOW_ISO


def test_amount_repair_redondea_a_centavos(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle),
        [rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.384")])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    assert Decimal(str(row_by_id(out, "Transaction", "TX-MSI-1")["amount"])) == Decimal("-10018.38")


def test_postedat_repair_sin_statement(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle),
        [rep("R-002", [ch("Transaction", "TX-MSI-1", "postedAt",
                          "2026-09-11T06:00:00Z", "2026-09-12T06:00:00Z")])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    assert row_by_id(out, "Transaction", "TX-MSI-1")["postedAt"] == "2026-09-12T06:00:00Z"


def test_postedat_dentro_del_periodo_del_statement(bundle_with_statement: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle_with_statement),
        [rep("R-003", [ch("Transaction", "TX-NORMAL", "postedAt",
                          "2026-09-15T06:00:00Z", "2026-09-20T06:00:00Z")])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    assert row_by_id(out, "Transaction", "TX-NORMAL")["postedAt"] == "2026-09-20T06:00:00Z"


def test_postedat_fuera_del_periodo_rechazado(bundle_with_statement: Path, tmp_path_factory) -> None:
    out_dir = tmp_path_factory.mktemp("out")
    with pytest.raises(repair.WritebackError, match="FUERA del periodo"):
        repair.apply_repairs(
            load.load_dataset(bundle_with_statement),
            [rep("R-003", [ch("Transaction", "TX-NORMAL", "postedAt",
                              "2026-09-15T06:00:00Z", "2026-10-05T06:00:00Z")])],
            output_dir=str(out_dir), now=REPAIR_NOW,
        )
    assert list(out_dir.iterdir()) == []  # fail-closed: nada escrito


def test_postedat_sin_zona_rechazado(bundle: Path, tmp_path_factory) -> None:
    with pytest.raises(repair.WritebackError, match="zona horaria"):
        repair.apply_repairs(
            load.load_dataset(bundle),
            [rep("R-003", [ch("Transaction", "TX-MSI-1", "postedAt",
                              "2026-09-11T06:00:00Z", "2026-09-12T06:00:00")])],
            output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
        )


def test_deletedat_repair_happy_path(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle),
        [rep("R-004", [ch("Transaction", "TX-OLD", "deletedAt", None, "2026-11-28T12:00:00Z")])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    assert row_by_id(out, "Transaction", "TX-OLD")["deletedAt"] == "2026-11-28T12:00:00Z"


def test_isduplicate_repair_happy_path(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle),
        [rep("R-005", [ch("Transaction", "TX-NORMAL", "isDuplicate", False, True)])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    assert row_by_id(out, "Transaction", "TX-NORMAL")["isDuplicate"] is True


def test_snapshot_amount_date_note_happy_path(bundle_with_snapshot: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle_with_snapshot),
        [rep("R-006", [
            ch("AccountBalanceSnapshot", "SNAP-1", "amount", "-1500.5", "1600.25"),
            ch("AccountBalanceSnapshot", "SNAP-1", "date", "2026-09-01T00:00:00Z", "2026-09-02T00:00:00Z"),
            ch("AccountBalanceSnapshot", "SNAP-1", "note", "Saldo al día", "ajuste evidencia-gated"),
        ])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    row = row_by_id(out, "AccountBalanceSnapshot", "SNAP-1")
    assert Decimal(str(row["amount"])) == Decimal("1600.25")
    assert row["date"] == "2026-09-02T00:00:00Z"
    assert row["note"] == "ajuste evidencia-gated"
    assert row["lastModifiedAt"] == REPAIR_NOW_ISO


# -------------------------------------------------------------------- create_anchor

def anchor_rep(account_id: str, amount: str, note: str | None = "Reparación saldo",
               date: str | None = None, rid: str = "R-ANCHOR") -> dict:
    spec = {"id": rid, "classification": "saldo faltante demostrado",
            "evidence": ["cuenta cuadra solo con un ajuste de " + amount],
            "op": "create_anchor", "accountId": account_id, "amount": amount}
    if note is not None:
        spec["note"] = note
    if date is not None:
        spec["date"] = date
    return spec


def anchor_uuid(bundle: Path, rid: str) -> str:
    root = json.loads((bundle / "repairs.json").read_text(encoding="utf-8"))["sourceBundle"] \
        if (bundle / "repairs.json").exists() else bundle.name
    return str(uuid_lib.uuid5(uuid_lib.NAMESPACE_URL, f"finanzas-repair:{root}:{rid}:snapshot")).upper()


def test_create_anchor_liability_firma_negativo(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle), [anchor_rep("AMEX-PLATINUM", "500")],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    anchor_id = anchor_uuid(bundle, "R-ANCHOR")
    snap = row_by_id(out, "AccountBalanceSnapshot", anchor_id)
    assert snap["kind"] == "manualAdjustment"
    assert Decimal(str(snap["amount"])) == Decimal("-500")  # creditCard → liability
    assert snap["accountId"] == "AMEX-PLATINUM"
    assert snap["date"] == REPAIR_NOW_ISO
    assert snap["note"] == "Reparación saldo"
    assert snap["createdAt"] == REPAIR_NOW_ISO

    mirror = row_by_id(out, "Transaction", anchor_id)  # el espejo COMPARTE id
    assert mirror["isDuplicate"] is True
    assert mirror["source"] == "manual"
    assert mirror["movementKindRaw"] == "adjustment"
    assert mirror["treatmentKindRaw"] == "valuationAdjustment"
    assert mirror["settlementPaidByRaw"] == "excluded"
    assert mirror["householdScopeRaw"] == "excluded"
    assert mirror.get("categoryId") is None  # categoría nil (clave omitida, como la app)
    assert mirror.get("statementId") is None
    assert Decimal(str(mirror["amount"])) == Decimal("-500")
    assert mirror["currency"] == "MXN"
    assert mirror["descriptionRaw"] == "Reparación saldo"
    assert mirror["postedAt"] == REPAIR_NOW_ISO

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["modelCounts"]["AccountBalanceSnapshot"] == 1
    assert manifest["modelCounts"]["Transaction"] == 5


def test_create_anchor_asset_firma_positivo_y_respeta_date(bundle_with_checking: Path,
                                                            tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle_with_checking),
        [anchor_rep("BANK-CHECKING", "1200.50", date="2026-10-31T06:00:00Z")],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    anchor_id = anchor_uuid(bundle_with_checking, "R-ANCHOR")
    snap = row_by_id(out, "AccountBalanceSnapshot", anchor_id)
    assert Decimal(str(snap["amount"])) == Decimal("1200.50")  # checking → positivo
    assert snap["date"] == "2026-10-31T06:00:00Z"
    assert row_by_id(out, "Transaction", anchor_id)["postedAt"] == "2026-10-31T06:00:00Z"


def test_create_anchor_nota_vacia_usa_balance(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle), [anchor_rep("AMEX-PLATINUM", "10", note="")],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    anchor_id = anchor_uuid(bundle, "R-ANCHOR")
    assert row_by_id(out, "Transaction", anchor_id)["descriptionRaw"] == "Balance"


def test_create_anchor_idempotente_segunda_vez_noop(bundle: Path, tmp_path_factory) -> None:
    repairs = [anchor_rep("AMEX-PLATINUM", "500")]
    out = repair.apply_repairs(
        load.load_dataset(bundle), repairs,
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    # re-aplicar sobre el bundle YA reparado: mismo uuid5 (linhaje) → no-op
    ds2 = load.load_dataset(out)
    with pytest.raises(repair.WritebackError, match="Nada pendiente"):
        repair.apply_repairs(ds2, repairs, output_dir=str(tmp_path_factory.mktemp("out2")), now=REPAIR_NOW)
    # nunca duplicar: el bundle sigue teniendo exactamente 1 snapshot y 5 txs
    assert len(read_rows(out, "AccountBalanceSnapshot")) == 1
    assert len(read_rows(out, "Transaction")) == 5
    # verify sobre el producto reporta applied
    report = repair.verify_repairs(out, repairs)
    assert report["summary"] == {"applied": 1, "pending": 0, "diverged": 0}


def test_reaplicar_cambios_ya_aplicados_da_error_amigable(bundle: Path, tmp_path_factory) -> None:
    repairs = [rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")])]
    out = repair.apply_repairs(
        load.load_dataset(bundle), repairs,
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    with pytest.raises(repair.WritebackError, match="Nada pendiente"):
        repair.apply_repairs(load.load_dataset(out), repairs,
                             output_dir=str(tmp_path_factory.mktemp("out2")), now=REPAIR_NOW)


# --------------------------------------------------------------------- rechazos

def test_amount_con_statement_id_rechazado(bundle_with_statement: Path, tmp_path_factory) -> None:
    out_dir = tmp_path_factory.mktemp("out")
    with pytest.raises(repair.WritebackError, match="SIN statement"):
        repair.apply_repairs(
            load.load_dataset(bundle_with_statement),
            [rep("R-001", [ch("Transaction", "TX-NORMAL", "amount", "-31674.00", "-31000.00")])],
            output_dir=str(out_dir), now=REPAIR_NOW,
        )
    assert list(out_dir.iterdir()) == []


def test_isduplicate_true_a_false_rechazado(bundle: Path, tmp_path_factory) -> None:
    with pytest.raises(repair.WritebackError, match="false→true"):
        repair.apply_repairs(
            load.load_dataset(bundle),
            [rep("R-005", [ch("Transaction", "TX-MSI-1", "isDuplicate", True, False)])],
            output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
        )


def test_descriptionraw_y_note_prohibidos(bundle: Path, tmp_path_factory) -> None:
    for field in ("descriptionRaw", "note"):
        with pytest.raises(repair.WritebackError, match="Campo prohibido|no reescribe la historia"):
            repair.apply_repairs(
                load.load_dataset(bundle),
                [rep("R-007", [ch("Transaction", "TX-MSI-1", field, "MSI 1/3", "otra cosa")])],
                output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
            )


def test_campo_fuera_de_whitelist_rechazado(bundle: Path, tmp_path_factory) -> None:
    with pytest.raises(repair.WritebackError, match="Campo no permitido"):
        repair.apply_repairs(
            load.load_dataset(bundle),
            [rep("R-007", [ch("Transaction", "TX-MSI-1", "categoryId", "BANK-FEES", "GM")])],
            output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
        )


def test_before_divergente_aborta_sin_escribir(bundle: Path, tmp_path_factory) -> None:
    out_dir = tmp_path_factory.mktemp("out")
    with pytest.raises(repair.WritebackError, match="divergieron"):
        repair.apply_repairs(
            load.load_dataset(bundle),
            [rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-9999.99", "-10018.39")])],
            output_dir=str(out_dir), now=REPAIR_NOW,
        )
    assert list(out_dir.iterdir()) == []  # fail-closed: ni la copia se hizo


def test_directorio_de_salida_existente_aborta(bundle: Path, tmp_path: Path) -> None:
    existing = tmp_path / "FinanceTracker-reparacion-2026-11-28T12-00-00Z.ftbackup"
    existing.mkdir()
    with pytest.raises(repair.WritebackError, match="Ya existe"):
        repair.apply_repairs(
            load.load_dataset(bundle),
            [rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")])],
            output_dir=str(tmp_path), now=REPAIR_NOW,
        )


def test_sin_evidencia_rechazado(bundle: Path, tmp_path_factory) -> None:
    weak = {"id": "R-008", "classification": "x",
            "changes": [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")]}
    with pytest.raises(repair.WritebackError, match="evidence"):
        repair.apply_repairs(load.load_dataset(bundle), [weak],
                             output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW)


def test_objetivo_repetido_entre_repairs_rechazado(bundle: Path, tmp_path_factory) -> None:
    with pytest.raises(repair.WritebackError, match="ya lo toca"):
        repair.apply_repairs(
            load.load_dataset(bundle),
            [rep("R-A", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-1.00")]),
             rep("R-B", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-2.00")])],
            output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
        )


# ------------------------------------------------------------ manifest / trazas

def test_manifest_hashes_y_counts_tras_repair(bundle_with_snapshot: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle_with_snapshot),
        [rep("R-006", [ch("AccountBalanceSnapshot", "SNAP-1", "amount", "-1500.5", "1600.25")]),
         rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    ok, why = validate_bundle_like_app(out)
    assert ok, why
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["modelCounts"]["AccountBalanceSnapshot"] == 1
    assert manifest["modelCounts"]["Transaction"] == 4
    assert manifest["schemaVersion"] == 7  # se preserva el del source


def test_repairs_json_deja_traza(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle),
        [rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")],
             classification="monto mal firmado", evidence=["pdf p.3 vs tx"])],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    traza = json.loads((out / "repairs.json").read_text(encoding="utf-8"))
    assert traza["sourceBundle"] == "synthetic.ftbackup"
    assert traza["createdAt"] == REPAIR_NOW_ISO
    entry = traza["repairs"][0]
    assert entry["id"] == "R-001"
    assert entry["classification"] == "monto mal firmado"
    assert entry["evidence"] == ["pdf p.3 vs tx"]
    assert entry["changes"] == [{"model": "Transaction", "id": "TX-MSI-1",
                                 "field": "amount", "status": "applied"}]
    assert traza["summary"] == {"applied": 1, "pending": 0, "diverged": 0}


# ------------------------------------------------------------- verify_repairs

def test_verify_repairs_aplica_y_reporta(bundle: Path, tmp_path_factory) -> None:
    repairs = [
        rep("R-A", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")]),
        rep("R-B", [ch("Transaction", "TX-NORMAL", "isDuplicate", False, True)]),
    ]
    ds = load.load_dataset(bundle)
    report = repair.verify_repairs(ds, repairs)
    assert report["summary"] == {"applied": 0, "pending": 2, "diverged": 0}
    assert all(r["status"] == "pending" for r in report["repairs"])

    out = repair.apply_repairs(ds, [repairs[0]],  # solo R-A
                               output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW)
    report2 = repair.verify_repairs(out, repairs)
    assert report2["summary"] == {"applied": 1, "pending": 1, "diverged": 0}
    by_id = {r["id"]: r["status"] for r in report2["repairs"]}
    assert by_id == {"R-A": "applied", "R-B": "pending"}


def test_verify_repairs_detecta_diverged(bundle: Path, tmp_path: Path) -> None:
    # alguien ya movió el monto a un tercer valor: ni before ni after
    mutated = tmp_path / "mutated.ftbackup"
    shutil.copytree(bundle, mutated)
    txs = read_rows(mutated, "Transaction")
    next(t for t in txs if t["id"] == "TX-MSI-1")["amount"] = -7777.00
    _write_models(mutated, {"Transaction": txs})
    _finalize_manifest(mutated)

    repairs = [rep("R-001", [ch("Transaction", "TX-MSI-1", "amount", "-10018.38", "-10018.39")])]
    report = repair.verify_repairs(mutated, repairs)  # acepta Path directo
    assert report["summary"] == {"applied": 0, "pending": 0, "diverged": 1}
    with pytest.raises(repair.WritebackError, match="divergieron"):
        repair.apply_repairs(load.load_dataset(mutated), repairs,
                             output_dir=str(tmp_path / "out"), now=REPAIR_NOW)


# ------------------------------------------------------------------ create_tx

def tx_rep(rid: str = "R-TX", **over) -> dict:
    spec = {"id": rid, "classification": "fila de estado nunca capturada",
            "evidence": ["PDF 28_oct_2026_-_27_nov_2026.pdf pág 2: AJUSTE DE DEBITO CUOTA ANUAL 2,656.50"],
            "op": "create_tx",
            "tx": {"accountId": "AMEX-PLATINUM", "postedAt": "2026-11-27T00:00:00Z",
                   "amount": "-2656.50", "descriptionRaw": "AJUSTE DE DEBITO CUOTA ANUAL",
                   "categoryId": "BANK-FEES", "flowKindRaw": "charge",
                   "movementKindRaw": "expense", "treatmentKindRaw": "regular"}}
    spec["tx"].update(over)
    return spec


def tx_uuid(bundle: Path, rid: str) -> str:
    root = json.loads((bundle / "repairs.json").read_text(encoding="utf-8"))["sourceBundle"] \
        if (bundle / "repairs.json").exists() else bundle.name
    return str(uuid_lib.uuid5(uuid_lib.NAMESPACE_URL, f"finanzas-repair:{root}:{rid}:tx")).upper()


def test_create_tx_happy_path(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle), [tx_rep()],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    row = row_by_id(out, "Transaction", tx_uuid(bundle, "R-TX"))
    assert row is not None
    assert Decimal(str(row["amount"])) == Decimal("-2656.50")
    assert row["flowKindRaw"] == "charge" and row["movementKindRaw"] == "expense"
    assert row["treatmentKindRaw"] == "regular" and row["source"] == "manual"
    assert row["isDuplicate"] is False and row["householdScopeRaw"] == "excluded"
    assert row["categoryId"] == "BANK-FEES"
    validate_bundle_like_app(out)  # hashes/counts del manifest como isValidBundle


def test_create_tx_credito_cardcredit_adjustment(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle),
        [tx_rep(rid="R-CR", amount="657.33", descriptionRaw="AJUSTE DE CREDITO CUOTA ANUAL",
                flowKindRaw="cardCredit", movementKindRaw="adjustment")],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    row = row_by_id(out, "Transaction", tx_uuid(bundle, "R-CR"))
    assert Decimal(str(row["amount"])) == Decimal("657.33")
    assert row["flowKindRaw"] == "cardCredit" and row["movementKindRaw"] == "adjustment"
    assert row["merchantNormalized"] == "AJUSTE DE CREDITO CUOTA ANUAL"


def test_create_tx_idempotente_segunda_vez_nada_pendiente(bundle: Path, tmp_path_factory) -> None:
    out = repair.apply_repairs(
        load.load_dataset(bundle), [tx_rep()],
        output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW,
    )
    estado = repair.verify_repairs(out, [tx_rep()])
    assert estado["summary"] == {"applied": 1, "pending": 0, "diverged": 0}
    with pytest.raises(repair.WritebackError, match="Nada pendiente"):
        repair.apply_repairs(load.load_dataset(out), [tx_rep()],
                             output_dir=str(tmp_path_factory.mktemp("out2")), now=REPAIR_NOW)


def test_create_tx_uuid_existente_con_otro_monto_aborta(bundle: Path, tmp_path_factory) -> None:
    dominante = tx_uuid(bundle, "R-TX")
    _write_models(bundle, {"Transaction": [{
        "id": dominante, "accountId": "AMEX-PLATINUM", "amount": -1.0,
        "postedAt": "2026-11-01T00:00:00Z", "descriptionRaw": "conflicto",
    }]})
    _finalize_manifest(bundle)
    with pytest.raises(repair.WritebackError, match="divergió"):
        repair.apply_repairs(load.load_dataset(bundle), [tx_rep()],
                             output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW)


def test_create_tx_sin_raws_obligatorios_rechazado(bundle: Path, tmp_path_factory) -> None:
    spec = tx_rep()
    del spec["tx"]["movementKindRaw"]
    with pytest.raises(repair.WritebackError, match="obligatorias"):
        repair.apply_repairs(load.load_dataset(bundle), [spec],
                             output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW)


def test_create_tx_categoria_inexistente_rechazada(bundle: Path, tmp_path_factory) -> None:
    with pytest.raises(repair.WritebackError, match="categoryId"):
        repair.apply_repairs(load.load_dataset(bundle), [tx_rep(categoryId="NO-EXISTE")],
                             output_dir=str(tmp_path_factory.mktemp("out")), now=REPAIR_NOW)
