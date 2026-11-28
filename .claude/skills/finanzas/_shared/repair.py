"""Repair — reparaciones evidencia-gated de defectos DEMOSTRADOS, sobre una COPIA.

Hermano de writeback.py: mismo patrón (shutil.copytree íntegro + re-serialización
de models/*.json + refresh de contentHashes/modelCounts del manifest), pero para
reparar filas puntuales con respaldo de evidencia, no para reclasificar.

Diferencias clave frente a writeback:
  - Contrato por repair con `before`/`after` → concurrencia optimista: si el valor
    actual de una fila ya no es `before` y tampoco es `after` (diverged), aborta
    con WritebackError ANTES de copiar nada. Si ya es `after` se trata como
    aplicado (no-op), que es lo que da idempotencia.
  - Whitelist estricta de modelos/campos; todo lo demás → WritebackError.
  - Manifiesto de trazabilidad `repairs.json` dentro del bundle de salida
    (la app lo ignora: isValidBundle/restore solo leen manifest + models).

IDEMPOTENCIA (comportamiento elegido y documentado): re-aplicar un set de repairs
que ya está aplicado NO escribe nada — apply_repairs lanza WritebackError
("Nada pendiente…") y verify_repairs reporta todo `applied`. create_anchor usa
UUIDs uuid5 deterministas: si las filas del ancla ya existen, es no-op.

Contrato de cada repair (el dinero SIEMPRE como string; Decimal internamente):
    {"id": "R-001", "classification": "...", "evidence": [...],  # opaco, va a repairs.json
     "changes": [ {"model": "Transaction" | "AccountBalanceSnapshot",
                   "id": "<uuid>", "field": "...", "before": ..., "after": ...} ]}

…o la operación especial de ancla:
    {"id": "R-002", "classification": "...", "evidence": [...],
     "op": "create_anchor", "accountId": "<uuid>", "amount": "500",
     "note": "…", "date": "2026-11-28T00:00:00Z"}

…o la creación de una transacción con evidencia (fila de estado de cuenta que
la app nunca capturó; la fecha es la IMPRESA en el PDF, no la de captura):
    {"id": "R-003", "classification": "...", "evidence": [...],
     "op": "create_tx",
     "tx": {"accountId": "<uuid>", "postedAt": "2026-11-27T00:00:00Z",
            "amount": "-2656.50", "descriptionRaw": "AJUSTE DE DEBITO CUOTA ANUAL",
            "categoryId": "<uuid?>", "flowKindRaw": "charge",
            "movementKindRaw": "expense", "treatmentKindRaw": "regular",
            "merchantNormalized": "…?", "householdScopeRaw": "excluded?",
            "note": "…?"}}
    amount se toma TAL CUAL (con signo); postedAt ISO con zona; los tres *Raw
    son OBLIGATORIOS (la app re-deriva los nil al restaurar y perdería la
    intención); categoryId opcional pero debe existir y no estar soft-deleted.
    Convenciones verificadas contra filas reales: crédito de reembolso →
    flowKindRaw="cardCredit" + movementKindRaw="adjustment"; cargo → "charge" +
    "expense"; defaults settlementPaidByRaw=householdScopeRaw="excluded",
    source="manual", fxRateToBase=1, isTransfer/isDuplicate=False.
    UUID determinista uuid5(…:{repair_id}:tx) → re-aplicar es no-op; si el id
    ya existe con OTRO monto → abort (diverged, fail-closed).

Operaciones permitidas (whitelist por modelo):
  Transaction:
    - amount    : SOLO si la tx tiene statementId None en el bundle (las ligadas a
                  un statement salen del PDF hasheado). Decimal quantize 0.01 y
                  verificación de ida-vuelta tras serializar (Decimal(str(v))).
    - postedAt  : ISO-8601 CON zona (Z o +hh:mm); si statementId != nil debe caer
                  dentro del periodo [periodStart, periodEnd] del statement.
    - deletedAt : solo None→timestamp.
    - isDuplicate: solo false→true.
    - note / descriptionRaw (y cualquier otro campo): PROHIBIDOS — la reparación
      no reescribe la historia narrada.
  AccountBalanceSnapshot:
    - amount (Decimal), date (ISO con zona), note.
  op "create_anchor": crea el par snapshot manualAdjustment + tx espejo con el
    shape EXACTO de BalanceSnapshotService.createMirrorTransaction
    (ManualAccountServices.swift:242-259), verificado contra un bundle REAL
    schema 15: el espejo COMPARTE id con el snapshot (51/51 espejos reales),
    isDuplicate=true, source="manual", movementKindRaw="adjustment",
    treatmentKindRaw="valuationAdjustment",
    settlementPaidByRaw=householdScopeRaw="excluded", categoría nil,
    fxRateToBase=1. El amount se firma negativo si la cuenta es liability
    (creditCard|loan, AccountType.isLiability).

    UUID determinista:
      uuid5(NAMESPACE_URL, f"finanzas-repair:{raiz}:{repair_id}:snapshot").upper()
    donde `raiz` es el nombre del bundle RAÍZ de la cadena de reparaciones
    (el bundle fuente si no viene de un repair; si ya trae repairs.json, el
    sourceBundle ahí anotado). NOTA: el diseño original planteaba sufijos
    :snapshot|:mirror para DOS ids; se descartó porque el espejo real comparte
    id con el snapshot (romperlo desincronizaría mirroredSnapshot(for:)). La
    raíz de linhaje —en vez del nombre inmediato— hace que re-aplicar sobre un
    bundle ya reparado re-derive el MISMO uuid5 (no-op) en vez de duplicar el ancla.

Toda fila tocada lleva bump de lastModifiedAt (para que mergeKeepingNewer la
aplique al restaurar); las filas de create_anchor nacen con `now`.

USO:
    from load import load_dataset
    from repair import apply_repairs, verify_repairs
    ds = load_dataset(Path("~/…/X.ftbackup"))
    out = apply_repairs(ds, repairs, output_dir=Path("/tmp"), label="reparacion")
    estado = verify_repairs(out, repairs)   # {repairs: […], summary: {applied, pending, diverged}}
"""
from __future__ import annotations

import json
import shutil
import uuid as uuid_lib
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from load import SUPPORTED_SCHEMA, load_dataset
from writeback import (
    VALID_FLOW,
    VALID_MOVEMENT,
    VALID_TREATMENT,
    WritebackError,
    _iso,
    _recompute_manifest_entries,
)

REPAIR_SCHEMA = SUPPORTED_SCHEMA

TX_ALLOWED_FIELDS = {"amount", "postedAt", "deletedAt", "isDuplicate"}
TX_FORBIDDEN_FIELDS = {"note", "descriptionRaw"}  # mensaje dedicado: no reescribir historia
SNAPSHOT_ALLOWED_FIELDS = {"amount", "date", "note"}

CENTS = Decimal("0.01")
LIABILITY_ACCOUNT_TYPES = {"creditCard", "loan"}  # AccountType.isLiability
MONEY_FIELDS = {"amount"}
TIMESTAMP_FIELDS = {"postedAt", "date", "deletedAt"}

_CHANGE_KEYS = {"model", "id", "field", "before", "after"}
_BASE_REPAIR_KEYS = {"id", "classification", "evidence"}
_ANCHOR_EXTRA_KEYS = {"op", "accountId", "amount", "note", "date"}
_TX_EXTRA_KEYS = {"op", "tx"}
_VALID_HOUSEHOLD_SCOPE = {"individual", "shared", "excluded"}


# ---------------------------------------------------------------- dinero / fechas

def _as_decimal(value: Any, what: str) -> Decimal:
    """String/int/Decimal → Decimal (bool explícitamente rechazado). Fail-closed."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise WritebackError(f"{what}: se espera string decimal, no {type(value).__name__}: {value!r}")
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as exc:
        raise WritebackError(f"{what}: no es un Decimal válido: {value!r}") from exc
    if not parsed.is_finite():
        raise WritebackError(f"{what}: no es finito: {value!r}")
    return parsed


def _json_number(value: Decimal) -> int | float:
    """Decimal → literal JSON con el estilo de la app: 150 (no 150.0) si es entero."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def _parse_ts(value: Any, what: str, *, require_zone: bool) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise WritebackError(f"{what}: se espera string ISO-8601 no vacío: {value!r}")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise WritebackError(f"{what}: no es ISO-8601 válido: {value!r}") from exc
    if require_zone and parsed.tzinfo is None:
        raise WritebackError(f"{what}: falta la zona horaria (Z o +hh:mm): {value!r}")
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _same(field: str, current: Any, expected: Any) -> bool:
    """Igualdad semántica por campo: Decimal para dinero, instantes para fechas."""
    if current is None or expected is None:
        return current is None and expected is None
    if field in MONEY_FIELDS:
        try:
            return Decimal(str(current)) == Decimal(str(expected))
        except InvalidOperation:
            return False
    if field in TIMESTAMP_FIELDS:
        try:
            return _parse_ts(current, "", require_zone=False) == _parse_ts(expected, "", require_zone=False)
        except WritebackError:
            return False
    return current == expected


def _fmt_current(value: Any) -> str:
    return "None" if value is None else repr(value)


# ------------------------------------------------------------------- planificación

def _validate_schema(ds: dict[str, Any]) -> None:
    schema = ds.get("manifest", {}).get("schemaVersion")
    if schema not in REPAIR_SCHEMA:
        raise WritebackError(
            f"schemaVersion={schema} no soportado para repair. Acepta {sorted(REPAIR_SCHEMA)}."
        )


def _row_index(ds: dict[str, Any], model: str) -> dict[str, dict[str, Any]]:
    return {row.get("id"): row for row in ds["models"][model]}


def _statement_of(ds: dict[str, Any], statement_id: Any, tx_id: str) -> dict[str, Any]:
    for stmt in ds["models"]["Statement"]:
        if stmt.get("id") == statement_id:
            return stmt
    raise WritebackError(
        f"Transaction {tx_id}: statementId {statement_id} no existe en Statement.json del bundle"
    )


def _validate_change(change: Any, ds: dict[str, Any]) -> dict[str, Any]:
    """Valida un cambio del contrato y devuelve la versión planificada con estado.

    Levanta WritebackError ante cualquier violación estructural (modelo/campo
    desconocido, tipos incorrectos, reglas de dirección). El estado
    applied/pending/diverged lo decide el valor actual de la fila.
    """
    if not isinstance(change, dict):
        raise WritebackError(f"Cambio que no es dict: {change!r}")
    unknown = set(change) - _CHANGE_KEYS
    if unknown:
        raise WritebackError(f"Claves no permitidas en change: {sorted(unknown)}. "
                             f"Permitidas: {sorted(_CHANGE_KEYS)}")
    model, row_id, field = change.get("model"), change.get("id"), change.get("field")
    if model not in ("Transaction", "AccountBalanceSnapshot"):
        raise WritebackError(f"Modelo no permitido: {model!r} (Transaction | AccountBalanceSnapshot)")
    if "before" not in change or "after" not in change:
        raise WritebackError(f"Cambio sin 'before'/'after': {change!r}")
    before, after = change["before"], change["after"]
    if model == "Transaction" and field in TX_FORBIDDEN_FIELDS:
        raise WritebackError(f"Campo prohibido en Transaction: '{field}' — la reparación "
                             f"no reescribe la historia narrada (note/descriptionRaw).")
    allowed = TX_ALLOWED_FIELDS if model == "Transaction" else SNAPSHOT_ALLOWED_FIELDS
    if field not in allowed:
        raise WritebackError(f"Campo no permitido en {model}: '{field}'. Permitidos: {sorted(allowed)}")

    row = _row_index(ds, model).get(row_id)
    if row is None:
        raise WritebackError(f"{model} id no encontrado en el bundle: {row_id!r}")

    planned: dict[str, Any] = {"model": model, "row_id": row_id, "field": field,
                               "before": before, "after": after, "write_value": after,
                               "target_decimal": None}
    what = f"{model}[{row_id}].{field}"

    if field == "amount" and model == "Transaction":
        if row.get("statementId") is not None:
            raise WritebackError(
                f"{what}: amount solo se repara en tx SIN statement (statementId="
                f"{row.get('statementId')}); el monto de una tx con statement sale del PDF hasheado."
            )
        _as_decimal(before, f"{what} before")  # valida formato
        target = _as_decimal(after, f"{what} after").quantize(CENTS)
        planned["after"] = str(target)
        planned["write_value"] = _json_number(target)
        planned["target_decimal"] = target
    elif field == "amount":
        _as_decimal(before, f"{what} before")
        target = _as_decimal(after, f"{what} after")
        planned["write_value"] = _json_number(target)
        planned["target_decimal"] = target
    elif field == "postedAt":
        new_ts = _parse_ts(after, f"{what} after", require_zone=True)
        _parse_ts(before, f"{what} before", require_zone=False)
        if row.get("statementId") is not None:
            stmt = _statement_of(ds, row["statementId"], str(row_id))
            start = _parse_ts(stmt["periodStart"], f"Statement[{stmt.get('id')}].periodStart",
                              require_zone=False)
            end = _parse_ts(stmt["periodEnd"], f"Statement[{stmt.get('id')}].periodEnd",
                            require_zone=False)
            if not (start <= new_ts <= end):
                raise WritebackError(
                    f"{what}: {after} cae FUERA del periodo del statement "
                    f"({stmt['periodStart']} → {stmt['periodEnd']})."
                )
    elif field in ("date", "deletedAt"):
        _parse_ts(after, f"{what} after", require_zone=True)
        if field == "deletedAt" and before is not None:
            raise WritebackError(f"{what}: deletedAt solo None→timestamp (before={before!r}).")
    elif field == "isDuplicate":
        if not isinstance(before, bool) or not isinstance(after, bool):
            raise WritebackError(f"{what}: before/after deben ser bool: {before!r} → {after!r}")
        if before is not False or after is not True:
            raise WritebackError(f"{what}: solo se permite false→true (no {before!r}→{after!r}).")
    elif field == "note":
        for tag, val in (("before", before), ("after", after)):
            if val is not None and not isinstance(val, str):
                raise WritebackError(f"{what} {tag}: se espera string o None: {val!r}")

    current = row.get(field)
    if _same(field, current, after):
        planned["status"] = "applied"
    elif _same(field, current, before):
        planned["status"] = "pending"
    else:
        planned["status"] = "diverged"
        planned["current"] = current
    return planned


def _lineage_source_name(bundle: Path) -> str:
    """Nombre del bundle RAÍZ de la cadena de reparaciones (para uuid5 estable).

    El output de apply_repairs escribe repairs.json.sourceBundle = raíz de su
    fuente, así re-aplicar un repair sobre un bundle derivado re-deriva el mismo
    uuid5 (no-op) en vez de duplicar el ancla.
    """
    provenance = bundle / "repairs.json"
    if provenance.is_file():
        try:
            root = json.loads(provenance.read_text(encoding="utf-8")).get("sourceBundle")
        except (json.JSONDecodeError, OSError):
            root = None
        if isinstance(root, str) and root:
            return root
    return bundle.name


def _anchor_uuid(lineage_root: str, repair_id: str) -> str:
    # Un solo uuid5 (sufijo :snapshot) compartido por snapshot y espejo: así lo
    # hace la app (createMirrorTransaction usa snapshot.id) y así lo traen los
    # 51/51 espejos del bundle real verificado.
    key = f"finanzas-repair:{lineage_root}:{repair_id}:snapshot"
    return str(uuid_lib.uuid5(uuid_lib.NAMESPACE_URL, key)).upper()


def _validate_anchor(repair_spec: dict[str, Any], ds: dict[str, Any], lineage_root: str,
                     now: datetime) -> dict[str, Any]:
    unknown = set(repair_spec) - (_BASE_REPAIR_KEYS | _ANCHOR_EXTRA_KEYS)
    if unknown:
        raise WritebackError(f"Claves no permitidas en create_anchor: {sorted(unknown)}. "
                             f"Permitidas: {sorted(_BASE_REPAIR_KEYS | _ANCHOR_EXTRA_KEYS)}")
    account_id = repair_spec.get("accountId")
    account = ds["accounts"].get(account_id)
    if account is None:
        raise WritebackError(f"create_anchor: accountId no existe en Account.json: {account_id!r}")
    if account.get("closedAt") or account.get("archivedAt"):
        raise WritebackError(f"create_anchor: la cuenta {account_id} está cerrada/archivada; "
                             f"restaurarla en la app antes de anclar saldos.")
    magnitude = _as_decimal(repair_spec.get("amount"), "create_anchor amount")
    if magnitude < 0:
        raise WritebackError(f"create_anchor amount: magnitud no negativa (se firma según la cuenta): "
                             f"{repair_spec.get('amount')!r}")
    signed = -magnitude if account.get("type") in LIABILITY_ACCOUNT_TYPES else magnitude
    date_raw = repair_spec.get("date") or _iso(now)
    _parse_ts(date_raw, "create_anchor date", require_zone=True)
    note = repair_spec.get("note")
    if note is not None and not isinstance(note, str):
        raise WritebackError(f"create_anchor note: se espera string o None: {note!r}")

    anchor_id = _anchor_uuid(lineage_root, repair_spec["id"])
    snap_exists = any(s.get("id") == anchor_id for s in ds["models"]["AccountBalanceSnapshot"])
    tx_exists = any(t.get("id") == anchor_id for t in ds["models"]["Transaction"])
    if snap_exists and tx_exists:
        return {"status": "applied", "anchor_id": anchor_id}
    if snap_exists or tx_exists:
        # ancla a medias (una fila sin la otra) — estado corrupto, fail-closed
        which = "AccountBalanceSnapshot" if snap_exists else "Transaction"
        raise WritebackError(
            f"create_anchor '{repair_spec['id']}': el uuid determinista {anchor_id} ya existe en "
            f"{which} pero NO en su contraparte — estado a medias, revisar a mano."
        )

    description = (note or "").strip() or "Balance"  # createMirrorTransaction: "" → "Balance"
    snapshot_row = {
        "id": anchor_id,
        "accountId": account_id,
        "date": date_raw,
        "amount": _json_number(signed),
        "kind": "manualAdjustment",
        "createdAt": _iso(now),
        "lastModifiedAt": _iso(now),
    }
    if note is not None:
        snapshot_row["note"] = note
    mirror_row = {
        "id": anchor_id,  # el espejo COMPARTE id con el snapshot (invariante de la app)
        "accountId": account_id,
        "postedAt": date_raw,
        "amount": _json_number(signed),
        "currency": account.get("currency") or "MXN",
        "descriptionRaw": description,
        "merchantNormalized": description,
        "fxRateToBase": 1,
        "isTransfer": False,
        "isDuplicate": True,
        "source": "manual",
        "movementKindRaw": "adjustment",
        "treatmentKindRaw": "valuationAdjustment",
        "settlementPaidByRaw": "excluded",
        "householdScopeRaw": "excluded",
        "lastModifiedAt": _iso(now),
    }
    return {
        "status": "pending",
        "anchor_id": anchor_id,
        "snapshot": snapshot_row,
        "mirror": mirror_row,
        "target_decimal": signed,
    }


def _tx_uuid(lineage_root: str, repair_id: str) -> str:
    key = f"finanzas-repair:{lineage_root}:{repair_id}:tx"
    return str(uuid_lib.uuid5(uuid_lib.NAMESPACE_URL, key)).upper()


_TX_SPEC_REQUIRED = {"accountId", "postedAt", "amount", "descriptionRaw",
                     "flowKindRaw", "movementKindRaw", "treatmentKindRaw"}
_TX_SPEC_OPTIONAL = {"merchantNormalized", "categoryId", "householdScopeRaw", "note"}


def _validate_tx(repair_spec: dict[str, Any], ds: dict[str, Any], lineage_root: str,
                 now: datetime) -> dict[str, Any]:
    unknown = set(repair_spec) - (_BASE_REPAIR_KEYS | _TX_EXTRA_KEYS)
    if unknown:
        raise WritebackError(f"Claves no permitidas en create_tx: {sorted(unknown)}. "
                             f"Permitidas: {sorted(_BASE_REPAIR_KEYS | _TX_EXTRA_KEYS)}")
    spec = repair_spec.get("tx")
    if not isinstance(spec, dict):
        raise WritebackError(f"create_tx '{repair_spec['id']}': falta 'tx' (dict con la fila a crear).")
    unknown = set(spec) - (_TX_SPEC_REQUIRED | _TX_SPEC_OPTIONAL)
    if unknown:
        raise WritebackError(f"create_tx '{repair_spec['id']}': claves no permitidas en tx: "
                             f"{sorted(unknown)}. Permitidas: "
                             f"{sorted(_TX_SPEC_REQUIRED | _TX_SPEC_OPTIONAL)}.")
    missing = _TX_SPEC_REQUIRED - set(spec)
    if missing:
        raise WritebackError(f"create_tx '{repair_spec['id']}': faltan claves obligatorias: "
                             f"{sorted(missing)} (los *Raw van explícitos porque la app "
                             f"re-deriva los nil al restaurar).")

    account_id = spec["accountId"]
    account = ds["accounts"].get(account_id)
    if account is None:
        raise WritebackError(f"create_tx: accountId no existe en Account.json: {account_id!r}")
    if account.get("closedAt") or account.get("archivedAt"):
        raise WritebackError(f"create_tx: la cuenta {account_id} está cerrada/archivada.")

    posted = _parse_ts(spec["postedAt"], "create_tx postedAt", require_zone=True)
    target = _as_decimal(spec["amount"], "create_tx amount").quantize(CENTS, ROUND_HALF_UP)

    if spec["flowKindRaw"] not in VALID_FLOW:
        raise WritebackError(f"create_tx flowKindRaw inválido: {spec['flowKindRaw']!r}. "
                             f"Válidos: {sorted(VALID_FLOW)}.")
    if spec["movementKindRaw"] not in VALID_MOVEMENT:
        raise WritebackError(f"create_tx movementKindRaw inválido: {spec['movementKindRaw']!r}. "
                             f"Válidos: {sorted(VALID_MOVEMENT)}.")
    if spec["treatmentKindRaw"] not in VALID_TREATMENT:
        raise WritebackError(f"create_tx treatmentKindRaw inválido: {spec['treatmentKindRaw']!r}. "
                             f"Válidos: {sorted(VALID_TREATMENT)}.")
    category_id = spec.get("categoryId")
    if category_id is not None:
        cat = ds["categories"].get(category_id)
        if cat is None:
            raise WritebackError(f"create_tx categoryId no existe en Category.json: {category_id!r}")
        if cat.get("deletedAt"):
            raise WritebackError(f"create_tx categoryId está soft-deleted: {category_id!r}")
    household = spec.get("householdScopeRaw", "excluded")
    if household not in _VALID_HOUSEHOLD_SCOPE:
        raise WritebackError(f"create_tx householdScopeRaw inválido: {household!r}. "
                             f"Válidos: {sorted(_VALID_HOUSEHOLD_SCOPE)}.")
    for field in ("descriptionRaw", "merchantNormalized", "note"):
        v = spec.get(field)
        if v is not None and not isinstance(v, str):
            raise WritebackError(f"create_tx {field}: se espera string o None: {v!r}")

    tx_id = _tx_uuid(lineage_root, repair_spec["id"])
    existing = next((t for t in ds["models"]["Transaction"] if t.get("id") == tx_id), None)
    if existing is not None:
        current = _as_decimal(existing.get("amount"), f"Transaction[{tx_id}].amount existente")
        if current == target:
            return {"status": "applied", "tx_id": tx_id}
        raise WritebackError(
            f"create_tx '{repair_spec['id']}': el uuid determinista {tx_id} ya existe con "
            f"amount {current} ≠ {target} — divergió, revisar a mano (fail-closed)."
        )

    description = spec["descriptionRaw"]
    row = {
        "id": tx_id,
        "accountId": account_id,
        "postedAt": _iso(posted.astimezone(UTC)) if posted.tzinfo else spec["postedAt"],
        "amount": _json_number(target),
        "currency": account.get("currency") or "MXN",
        "descriptionRaw": description,
        "merchantNormalized": spec.get("merchantNormalized") or description,
        "fxRateToBase": 1,
        "isTransfer": False,
        "isDuplicate": False,
        "source": "manual",
        "flowKindRaw": spec["flowKindRaw"],
        "movementKindRaw": spec["movementKindRaw"],
        "treatmentKindRaw": spec["treatmentKindRaw"],
        "settlementPaidByRaw": "excluded",
        "householdScopeRaw": household,
        "lastModifiedAt": _iso(now),
    }
    if category_id is not None:
        row["categoryId"] = category_id
    if spec.get("note") is not None:
        row["note"] = spec["note"]
    return {"status": "pending", "tx_id": tx_id, "row": row, "target_decimal": target}


def _validate_repair_shape(repair_spec: Any) -> None:
    if not isinstance(repair_spec, dict):
        raise WritebackError(f"Repair que no es dict: {repair_spec!r}")
    has_op, has_changes = "op" in repair_spec, "changes" in repair_spec
    allowed = _BASE_REPAIR_KEYS | (_ANCHOR_EXTRA_KEYS | _TX_EXTRA_KEYS if has_op else {"changes"})
    unknown = set(repair_spec) - allowed
    if unknown:
        raise WritebackError(f"Claves no permitidas en repair: {sorted(unknown)}. "
                             f"Permitidas: {sorted(allowed)}")
    rid = repair_spec.get("id")
    if not isinstance(rid, str) or not rid.strip():
        raise WritebackError(f"Repair sin 'id' (string no vacío): {repair_spec!r}")
    classification = repair_spec.get("classification")
    if not isinstance(classification, str) or not classification.strip():
        raise WritebackError(f"Repair '{rid}' sin 'classification' (string no vacío): "
                             f"reparar exige clasificar el defecto.")
    evidence = repair_spec.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise WritebackError(f"Repair '{rid}' sin 'evidence' (lista no vacía): "
                             f"las reparaciones son evidencia-gated.")
    if has_op == has_changes:
        raise WritebackError(f"Repair '{rid}': exactamente uno de 'op' o 'changes', "
                             f"no {'ambos' if has_op else 'ninguno'}.")


def _plan(ds: dict[str, Any], repairs: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Valida TODO el contrato contra el dataset y clasifica cada cambio.

    Levanta WritebackError ante cualquier violación estructural. El diverged NO
    levanta aquí (verify_repairs lo reporta); apply_repairs decide abortar.
    """
    _validate_schema(ds)
    lineage_root = _lineage_source_name(Path(ds["bundle"]))
    changes: list[dict[str, Any]] = []
    anchors: list[dict[str, Any]] = []
    created_txs: list[dict[str, Any]] = []
    seen_targets: dict[tuple[str, str, str], str] = {}
    seen_repair_ids: set[str] = set()

    for repair_spec in repairs:
        _validate_repair_shape(repair_spec)
        rid = repair_spec["id"]
        if rid in seen_repair_ids:
            raise WritebackError(f"Repair id duplicado en el set: {rid!r}")
        seen_repair_ids.add(rid)

        if "op" in repair_spec:
            if repair_spec["op"] == "create_anchor":
                anchors.append(_validate_anchor(repair_spec, ds, lineage_root, now))
                continue
            if repair_spec["op"] == "create_tx":
                created_txs.append(_validate_tx(repair_spec, ds, lineage_root, now))
                continue
            raise WritebackError(f"Repair '{rid}': op desconocida: {repair_spec['op']!r} "
                                 f"(solo 'create_anchor' | 'create_tx').")

        for change in repair_spec.get("changes") or []:
            if not isinstance(change, dict) or "model" not in change or "id" not in change or "field" not in change:
                raise WritebackError(f"Repair '{rid}': change incompleto: {change!r}")
            target = (str(change.get("model")), str(change.get("id")), str(change.get("field")))
            if target in seen_targets:
                raise WritebackError(f"Repair '{rid}': el objetivo {target} ya lo toca el repair "
                                     f"'{seen_targets[target]}' — un set no repite objetivos.")
            seen_targets[target] = rid
            changes.append(_validate_change(change, ds))

    return {"changes": changes, "anchors": anchors, "created_txs": created_txs,
            "lineage_root": lineage_root}


def _summary_of(changes: list[dict[str, Any]], anchors: list[dict[str, Any]],
                created_txs: list[dict[str, Any]] | None = None) -> dict[str, int]:
    counts = {"applied": 0, "pending": 0, "diverged": 0}
    for entry in [*changes, *anchors, *(created_txs or [])]:
        counts[entry["status"]] += 1
    return counts


def _trace_entries(repairs: list[dict[str, Any]], plan: dict[str, Any],
                   *, post_run: bool) -> list[dict[str, Any]]:
    """Entrada de reporte por repair (id/classification/cambios con estado).

    post_run=True traduce 'pending'→'applied' (lo que ESTE apply dejó en el
    bundle de salida); post_run=False deja el estado vivo del dataset.
    """
    def norm(status: str) -> str:
        return "applied" if post_run and status == "pending" else status

    entries: list[dict[str, Any]] = []
    change_iter = iter(plan["changes"])
    anchor_iter = iter(plan["anchors"])
    tx_iter = iter(plan["created_txs"])
    for repair_spec in repairs:
        entry = {"id": repair_spec["id"], "classification": repair_spec.get("classification"),
                 "changes": []}
        if "op" in repair_spec:
            if repair_spec["op"] == "create_anchor":
                anchor = next(anchor_iter)
                entry["op"] = repair_spec["op"]
                entry["changes"].append({"op": "create_anchor", "id": anchor["anchor_id"],
                                         "status": norm(anchor["status"])})
            else:
                created = next(tx_iter)
                entry["op"] = repair_spec["op"]
                entry["changes"].append({"op": "create_tx", "id": created["tx_id"],
                                         "status": norm(created["status"])})
        else:
            for _ in repair_spec.get("changes") or []:
                change = next(change_iter)
                entry["changes"].append({"model": change["model"], "id": change["row_id"],
                                         "field": change["field"], "status": norm(change["status"])})
        statuses = [c["status"] for c in entry["changes"]]
        entry["status"] = statuses[0] if len(set(statuses)) == 1 else "mixed"
        entries.append(entry)
    return entries


# ---------------------------------------------------------------------- aplicación

def _apply_plan(out_dir: Path, plan: dict[str, Any], now: datetime) -> list[str]:
    """Aplica el plan sobre la copia: re-serializa modelos tocados y verifica dinero.

    El dinero se verifica de ida-vuelta (Decimal(str(v)) == objetivo) ANTES de
    escribir cada archivo a disco.
    """
    pending_changes = [c for c in plan["changes"] if c["status"] == "pending"]
    pending_anchors = [a for a in plan["anchors"] if a["status"] == "pending"]
    pending_txs = [t for t in plan["created_txs"] if t["status"] == "pending"]

    groups: dict[str, dict[str, list[dict[str, Any]]]] = {"Transaction": {}, "AccountBalanceSnapshot": {}}
    for change in pending_changes:
        groups[change["model"]].setdefault(change["row_id"], []).append(change)
    anchor_rows: dict[str, list[dict[str, Any]]] = {"Transaction": [], "AccountBalanceSnapshot": []}
    money_checks: list[tuple[str, dict[str, Any]]] = []
    for anchor in pending_anchors:
        anchor_rows["AccountBalanceSnapshot"].append(anchor["snapshot"])
        anchor_rows["Transaction"].append(anchor["mirror"])
        for model in ("AccountBalanceSnapshot", "Transaction"):
            money_checks.append((model, {"row_id": anchor["anchor_id"], "field": "amount",
                                         "target_decimal": anchor["target_decimal"]}))
    for created in pending_txs:
        anchor_rows["Transaction"].append(created["row"])
        money_checks.append(("Transaction", {"row_id": created["tx_id"], "field": "amount",
                                             "target_decimal": created["target_decimal"]}))

    touched: set[str] = set()
    for model in sorted(groups):
        rows_path = out_dir / "models" / f"{model}.json"
        rows = json.loads(rows_path.read_text(encoding="utf-8"))
        for row in rows:
            row_id = row.get("id")
            if row_id in groups[model]:
                for change in groups[model][row_id]:
                    row[change["field"]] = change["write_value"]
                    # REGLA CRÍTICA (igual que writeback): bump para mergeKeepingNewer
                    row["lastModifiedAt"] = _iso(now)
                    if change["target_decimal"] is not None:
                        money_checks.append((model, change))
        for anchor_row in anchor_rows[model]:
            if any(r.get("id") == anchor_row["id"] for r in rows):
                raise WritebackError(f"create_anchor: id ya presente tras copiar "
                                     f"({model} {anchor_row['id']}) — abort sin duplicar.")
            rows.append(anchor_row)
        text = json.dumps(rows, ensure_ascii=False, indent=2, sort_keys=True)
        _verify_money_roundtrip(model, text, money_checks)
        rows_path.write_text(text, encoding="utf-8")
        touched.add(model)
    return sorted(touched)


def _verify_money_roundtrip(model: str, text: str, checks: list[tuple[str, dict[str, Any]]]) -> None:
    """Re-leer el JSON serializado y afirmar Decimal(str(v)) == objetivo por cambio de dinero."""
    relevant = [c for m, c in checks if m == model]
    if not relevant:
        return
    reloaded = {row.get("id"): row for row in json.loads(text)}
    for check in relevant:
        row = reloaded.get(check["row_id"])
        if row is None:
            raise WritebackError(f"verificación de dinero: fila {check['row_id']!r} desapareció "
                                 f"al serializar {model}.")
        got = _as_decimal(row.get(check["field"]), f"{model}[{check['row_id']}].{check['field']} re-leído")
        if got != check["target_decimal"]:
            raise WritebackError(
                f"verificación de dinero: {model}[{check['row_id']}].{check['field']} serializa "
                f"{got} ≠ objetivo {check['target_decimal']} — abort antes de escribir."
            )


def _write_repair_manifest(out_dir: Path, ds: dict[str, Any], plan: dict[str, Any],
                           repairs: list[dict[str, Any]], now: datetime, label: str) -> None:
    """Trazabilidad: qué repairs, con qué evidencia y en qué quedó cada cambio.

    El estado se registra POST-run: lo que este apply aplicó queda 'applied'
    (el plan lo marca 'pending' porque era lo faltante ANTES de escribir).
    """
    entries = _trace_entries(repairs, plan, post_run=True)
    for repair_spec, entry in zip(repairs, entries, strict=True):
        entry["evidence"] = repair_spec.get("evidence")  # opaco, tal cual del contrato
    plan_summary = _summary_of(plan["changes"], plan["anchors"], plan["created_txs"])
    payload = {
        "tool": "finanzas-skill repair.py",
        "label": label,
        "createdAt": _iso(now),
        "sourceBundle": plan["lineage_root"],
        "schemaVersion": ds.get("manifest", {}).get("schemaVersion"),
        # resumen post-run: lo que este apply dejó aplicado en el bundle de salida
        "summary": {"applied": plan_summary["applied"] + plan_summary["pending"],
                    "pending": 0, "diverged": 0},
        "repairs": entries,
    }
    (out_dir / "repairs.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )


def apply_repairs(
    ds: dict[str, Any],
    repairs: list[dict[str, Any]],
    output_dir: Path | None = None,
    now: datetime | None = None,
    label: str = "reparacion",
) -> Path:
    """Genera un .ftbackup COPIA con las reparaciones aplicadas.

    Args:
      ds: dataset cargado por load.load_dataset()
      repairs: lista de dicts con el contrato del módulo (ver docstring).
      output_dir: dónde escribir el bundle (default: cwd).
      now: timestamp para lastModifiedAt/createdAt (default: utcnow).
      label: sufijo del nombre del bundle.

    Fail-closed: valida TODO (contrato + before/after contra los valores
    actuales) ANTES de copiar; aborta con WritebackError si algún `before` ya
    divergió, si el directorio de salida existe, o si alguna verificación de
    dinero no da la ida-vuelta. Re-aplicar un set ya aplicado → error amigable
    "Nada pendiente" (no escribe nada).

    Devuelve la ruta al .ftbackup generado (con repairs.json de trazabilidad).
    NO restaura nada — el usuario lo hace manual.
    """
    now = now or datetime.now(UTC)
    repairs = list(repairs or [])
    if not repairs:
        raise WritebackError("Sin reparaciones que aplicar.")

    plan = _plan(ds, repairs, now)

    diverged = [c for c in plan["changes"] if c["status"] == "diverged"]
    if diverged:
        details = "; ".join(
            f"{c['model']}[{c['row_id']}].{c['field']}: actual={_fmt_current(c.get('current'))} "
            f"before={_fmt_current(c['before'])} after={_fmt_current(c['after'])}"
            for c in diverged
        )
        raise WritebackError(f"Concurrencia optimista: {len(diverged)} cambio(s) divergieron "
                             f"(el bundle ya no tiene el valor `before`). {details}")

    summary = _summary_of(plan["changes"], plan["anchors"], plan["created_txs"])
    if summary["pending"] == 0:
        raise WritebackError(
            "Nada pendiente: todos los repairs ya están aplicados en este bundle "
            "(verify_repairs los reporta 'applied'). No se escribió nada."
        )

    source_bundle = Path(ds["bundle"])
    stamp = now.strftime("%Y-%m-%dT%H-%M-%SZ")
    name = f"FinanceTracker-{label}-{stamp}.ftbackup"
    out_dir = Path(output_dir) / name if output_dir else Path.cwd() / name
    if out_dir.exists():
        raise WritebackError(f"Ya existe {out_dir}")

    shutil.copytree(source_bundle, out_dir)
    touched = _apply_plan(out_dir, plan, now)
    if touched:
        _recompute_manifest_entries(out_dir, touched)
    _write_repair_manifest(out_dir, ds, plan, repairs, now, label)
    return out_dir


def verify_repairs(
    ds_or_bundle: dict[str, Any] | Path,
    repairs: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Clasifica cada cambio de cada repair contra el bundle/dataset actual.

    Cada cambio queda 'applied' (actual==after), 'pending' (actual==before) o
    'diverged' (ninguno). Los create_anchor: 'applied' si AMBAS filas del ancla
    existen, 'diverged' si existe solo una, 'pending' si no existe ninguna.
    Los create_tx: 'applied' si la fila con el uuid determinista existe (con el
    monto pactado), 'pending' si no existe (monto distinto → WritebackError).

    Returns:
      {"repairs": [{"id", "classification", "status", "changes": […]}],
       "summary": {"applied": n, "pending": n, "diverged": n}}
    """
    now = now or datetime.now(UTC)
    ds = ds_or_bundle if isinstance(ds_or_bundle, dict) else load_dataset(Path(ds_or_bundle))
    repairs = list(repairs or [])
    plan = _plan(ds, repairs, now)
    return {"repairs": _trace_entries(repairs, plan, post_run=False),
            "summary": _summary_of(plan["changes"], plan["anchors"], plan["created_txs"])}
