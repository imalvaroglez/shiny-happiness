"""Reconciliación estados-de-cuenta PDF ↔ datos de la app FinanceTracker (.ftbackup).

Compara la evidencia transcrita de los PDF (*.statement.json) contra las
transacciones vivas del bundle de la app, con matching GLOBAL (los ciclos se
pisan por 1 día: una fila facturada el último día del ciclo suele estar
capturada 1-2 días después, ya dentro del ciclo siguiente).

Uso:
    python3 -I tools/reconcile/reconcile.py \
        --bundle /path/a/X.ftbackup \
        --evidence /dir/con/*.statement.json \
        --checkpoints /path/checkpoints.json \
        --out /dir/salida [--payments-audit] [--as-of YYYY-MM-DD]

Salidas (en --out):
    reconciliation-diff.json   — hallazgos estructurados por estado.
    reconciliation-tables.md   — tabla legible por ciclo.

Dinero SIEMPRE Decimal (nunca float). Determinista: misma entrada → mismo
output. Solo lectura del bundle. Exit 0 siempre que genere el diff; exit 2 en
errores reales (bundle inválido, cuentas irresolubles, evidencia ausente).
"""
from __future__ import annotations

import argparse
import importlib.util
import itertools
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_SHARED = REPO_ROOT / ".claude" / "skills" / "finanzas" / "_shared"

# Ventanas y umbrales de matching (spec reconciliación 2026-12).
MATCH_WINDOW_DAYS = 3            # |fecha_app − fecha_pdf| ≤ 3 días
PAYMENT_WINDOW_DAYS = 2          # auditoría de pagos: ±2 días
AGG_TOLERANCE = Decimal("0.02")  # Σ|montos| == |monto| ±0.02 en N:1 / 1:N
AMOUNT_MISMATCH_JACCARD = Decimal("0.5")  # umbral "merchant-like"
MAX_AGG_SIZE = 6                 # tope de tamaño de subconjunto en N:1 / 1:N
MAX_AGG_STEPS = 20000            # presupuesto de búsqueda por grupo

CENT = Decimal("0.01")
ZERO = Decimal("0")
MATCHED_CLASSES = ("match", "date_offset", "match_aggregate", "match_split")

# Tokens-basura que anteceden al comercio real (spec): pasarelas y ruido.
PREFIX_TOKENS = {
    "payu", "mercadopago", "netpay", "tst", "paypal", "pp", "uber", "trip",
    "http", "https", "mkt", "retail",
}
_REF_RE = re.compile(r"^(rfc|ref)[\w./-]*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Carga del skill por ruta (patrón de review/scripts/report.py; -I safe)
# ---------------------------------------------------------------------------

def _load_skill_module() -> Any:
    spec = importlib.util.spec_from_file_location("finanzas_load", SKILL_SHARED / "load.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["finanzas_load"] = mod  # dataclasses lo busca en sys.modules
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


# ---------------------------------------------------------------------------
# Utilidades Decimal / fecha / texto
# ---------------------------------------------------------------------------

def to_decimal(v: Any) -> Decimal:
    """Decimal exacto desde string o número JSON (str evita el binario de float)."""
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def cents(v: Decimal) -> Decimal:
    """Quantiza a centavos para comparar 'igual al centavo'."""
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def money_str(v: Decimal) -> str:
    return str(cents(v))


def parse_day(s: str | None) -> date | None:
    """'2026-10-12' o ISO '2026-10-12T06:00:00Z' → date."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def delta_days(a: date, b: date) -> int:
    return (a - b).days


def normalize_tokens(text: str) -> frozenset[str]:
    """Tokens normalizados para similitud: minúsculas, sin RFC/REF, sin
    prefijos de pasarela (PAYU/MERCADOPAGO/NETPAY/TST/PAYPAL/PP/UBER TRIP/
    HTTP...), sin tokens puramente numéricos ni de 1 carácter."""
    raw = re.split(r"[^a-záéíóúüñ0-9]+", text.lower())
    out = set()
    for tok in raw:
        if not tok or len(tok) <= 1:
            continue
        if tok.isdigit() or _REF_RE.match(tok):
            continue
        if tok in PREFIX_TOKENS:
            continue
        out.add(tok)
    return frozenset(out)


def jaccard(a: frozenset[str], b: frozenset[str]) -> Decimal:
    if not a or not b:
        return ZERO
    return (Decimal(len(a & b)) / Decimal(len(a | b))).quantize(CENT, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Modelos planos
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PdfRow:
    """Fila de una sección de un estado PDF (evidencia transcrita)."""
    slug: str
    account: str          # "platinum" | "gold"
    section: str          # national|foreign|msi|financial|credits
    page: int
    index: int            # posición dentro de la sección (orden de lectura)
    day: date
    description: str
    amount: Decimal       # con signo: cargos < 0, créditos > 0
    file: str             # basename del PDF fuente
    note: str | None = None

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.slug, self.section, self.index)


@dataclass(frozen=True)
class AppTx:
    """Transacción viva de la app perteneciente a una cuenta Amex objetivo."""
    id8: str
    account: str
    day: date
    amount: Decimal       # con signo: compras < 0, pagos/recibos > 0
    description: str
    merchant: str
    tokens: frozenset[str]

    @property
    def key(self) -> str:
        return self.id8


@dataclass
class Statement:
    slug: str
    account: str
    period_start: date
    period_end: date
    summary: dict[str, str]
    payments: list[dict[str, Any]]
    rows: list[PdfRow]
    source_file: str = ""


@dataclass
class AnyTx:
    """Tx viva de CUALQUIER cuenta del bundle (auditoría de pagos)."""
    id8: str
    account_id: str
    account_label: str
    day: date
    amount: Decimal
    description: str
    is_transfer: bool
    transfer_group: str | None


@dataclass
class Finding:
    cls: str              # match|date_offset|match_aggregate|match_split|
                          # amount_mismatch|pdf_only|ambiguous
    row: PdfRow
    txs: list[AppTx] = field(default_factory=list)
    delta_days: int | None = None
    delta_amount: Decimal | None = None
    detail: str = ""


# ---------------------------------------------------------------------------
# Entrada: bundle, evidencia, checkpoints
# ---------------------------------------------------------------------------

def resolve_target_accounts(accounts: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Resuelve platinum/gold por institution+nickname (nada de ids hardcodeados)."""
    resolved: dict[str, dict[str, Any]] = {}
    for acc in accounts.values():
        if acc.get("type") != "creditCard":
            continue
        hay = f"{acc.get('institution', '')} {acc.get('nickname', '')}".lower()
        for target in ("platinum", "gold"):
            if target in hay and target not in resolved:
                resolved[target] = acc
    return resolved


def load_app_transactions(ds: dict[str, Any], targets: dict[str, dict[str, Any]],
                           as_of: date | None) -> list[AppTx]:
    """Txs vivas (sin deletedAt ni isDuplicate) de las cuentas objetivo."""
    target_ids = {acc["id"]: name for name, acc in targets.items()}
    out: list[AppTx] = []
    for t in ds["transactions"]:
        if t.get("deletedAt") is not None or t.get("isDuplicate"):
            continue
        name = target_ids.get(t.get("accountId"))
        if name is None:
            continue
        day = parse_day(t.get("postedAt"))
        if day is None or (as_of is not None and day > as_of):
            continue
        desc = t.get("descriptionRaw") or t.get("merchantNormalized") or ""
        out.append(AppTx(
            id8=(t.get("id") or "")[:8].upper(),
            account=name,
            day=day,
            amount=to_decimal(t.get("amount", 0)),
            description=desc,
            merchant=t.get("merchantNormalized") or "",
            tokens=normalize_tokens(f"{desc} {t.get('merchantNormalized') or ''}"),
        ))
    out.sort(key=lambda t: (t.day, t.id8))  # orden canónico estable
    return out


def load_all_transactions(ds: dict[str, Any]) -> list[AnyTx]:
    labels = {a["id"]: f"{a.get('institution', '')}/{a.get('nickname', '')}"
              for a in ds["accounts"].values()}
    out: list[AnyTx] = []
    for t in ds["transactions"]:
        if t.get("deletedAt") is not None or t.get("isDuplicate"):
            continue
        day = parse_day(t.get("postedAt"))
        if day is None:
            continue
        out.append(AnyTx(
            id8=(t.get("id") or "")[:8].upper(),
            account_id=t.get("accountId", ""),
            account_label=labels.get(t.get("accountId"), "?"),
            day=day,
            amount=to_decimal(t.get("amount", 0)),
            description=t.get("descriptionRaw") or t.get("merchantNormalized") or "",
            is_transfer=bool(t.get("isTransfer")),
            transfer_group=t.get("transferGroupID"),
        ))
    out.sort(key=lambda t: (t.day, t.id8))
    return out


def load_statements(evidence_dir: Path) -> list[Statement]:
    """Carga todos los *.statement.json ordenados por slug."""
    statements: list[Statement] = []
    for p in sorted(evidence_dir.glob("*.statement.json")):
        raw = json.loads(p.read_text(encoding="utf-8"))
        src_file = Path(str((raw.get("source") or {}).get("file", ""))).name or p.name
        rows: list[PdfRow] = []
        for sec in raw.get("sections", []):
            for i, r in enumerate(sec.get("rows", [])):
                day = parse_day(r.get("date"))
                if day is None:
                    continue
                rows.append(PdfRow(
                    slug=raw["slug"], account=raw.get("account", ""),
                    section=sec.get("section", ""), page=int(sec.get("page", 0)),
                    index=i, day=day, description=r.get("description", ""),
                    amount=to_decimal(r.get("amount", "0")), file=src_file,
                    note=r.get("note")))
        statements.append(Statement(
            slug=raw["slug"], account=raw.get("account", ""),
            period_start=parse_day(raw.get("periodStart")) or date.min,
            period_end=parse_day(raw.get("periodEnd")) or date.max,
            summary={k: str(v) for k, v in (raw.get("summary") or {}).items()},
            payments=list(raw.get("payments") or []),
            rows=rows, source_file=src_file))
    if not statements:
        raise FileNotFoundError(f"No hay *.statement.json en {evidence_dir}")
    statements.sort(key=lambda s: s.slug)
    return statements


def load_checkpoints(path: Path) -> dict[str, dict[str, str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {s["slug"]: {k: str(v) for k, v in (s.get("checkpoints") or {}).items()}
            for s in data.get("statements", [])}


# ---------------------------------------------------------------------------
# Matching global 1:1
# ---------------------------------------------------------------------------

def _edge_quality(tx: AppTx, row: PdfRow) -> tuple[Decimal, int]:
    """(similitud de descripción, |Δd|): más similitud y menos días ganan."""
    return (jaccard(tx.tokens, normalize_tokens(row.description)),
            abs(delta_days(tx.day, row.day)))


def match_global(txs: list[AppTx], rows: list[PdfRow]) -> tuple[dict, dict, dict]:
    """Matching 1:1 global: cada tx a lo MÁS UNA fila de TODOS los estados.

    Clave de match: |monto| igual al centavo, mismo signo (cargos↔cargos,
    créditos↔créditos) y |Δd| ≤ 3. Empate exacto de (similitud, |Δd|) entre
    dos filas libres que reclaman la misma tx → ambiguous con ambas; nunca
    se deduplica por cuenta propia.
    """
    edges_by_tx: dict[str, list[tuple[AppTx, PdfRow]]] = {t.key: [] for t in txs}
    for tx, row in itertools.product(txs, rows):
        if (tx.amount > 0) != (row.amount > 0):
            continue
        if cents(abs(tx.amount)) != cents(abs(row.amount)):
            continue
        if abs(delta_days(tx.day, row.day)) > MATCH_WINDOW_DAYS:
            continue
        edges_by_tx[tx.key].append((tx, row))

    all_edges = [e for es in edges_by_tx.values() for e in es]
    all_edges.sort(key=lambda e: (
        -_edge_quality(e[0], e[1])[0],          # similitud ↓
        _edge_quality(e[0], e[1])[1],           # |Δd| ↑
        e[0].day, e[0].id8, e[1].slug, e[1].section, e[1].index))

    assigned_tx: dict[str, PdfRow] = {}
    assigned_row: dict[tuple[str, str, int], AppTx] = {}
    ambiguous: dict[str, list[PdfRow]] = {}
    consumed_rows: set[tuple[str, str, int]] = set()

    def row_free(r: PdfRow) -> bool:
        return r.key not in assigned_row and r.key not in consumed_rows

    for tx, row in all_edges:
        if tx.key in assigned_tx or tx.key in ambiguous or not row_free(row):
            continue
        q = _edge_quality(tx, row)
        tied = [r2 for (_, r2) in edges_by_tx[tx.key]
                if r2.key != row.key and row_free(r2) and _edge_quality(tx, r2) == q]
        if tied:
            group = sorted([row] + tied, key=lambda r: (r.slug, r.section, r.index))
            ambiguous[tx.key] = group
            for r in group:
                consumed_rows.add(r.key)
        else:
            assigned_tx[tx.key] = row
            assigned_row[row.key] = tx
    return assigned_tx, assigned_row, ambiguous


# ---------------------------------------------------------------------------
# Grupos N:1 (aggregate) y 1:N (split)
# ---------------------------------------------------------------------------

def _find_subset(amounts: list[Decimal], target: Decimal) -> list[int] | None:
    """Primer subconjunto (tamaño ≥2, lexicográfico, presupuesto acotado) cuya
    Σ|montos| == |target| ± AGG_TOLERANCE. None si no lo hay."""
    steps = 0
    for size in range(2, min(MAX_AGG_SIZE, len(amounts)) + 1):
        for combo in itertools.combinations(range(len(amounts)), size):
            steps += 1
            if steps > MAX_AGG_STEPS:
                return None
            if abs(sum((abs(amounts[i]) for i in combo), ZERO) - abs(target)) <= AGG_TOLERANCE:
                return list(combo)
    return None


def find_aggregates(rows: list[PdfRow], txs: list[AppTx]) -> dict[tuple[str, str, int], list[AppTx]]:
    """N txs de la app → 1 fila PDF (p.ej. 4 cuotas Amazon → 'Amazon MSI')."""
    out: dict[tuple[str, str, int], list[AppTx]] = {}
    taken: set[str] = set()
    for row in sorted(rows, key=lambda r: (r.slug, r.section, r.index)):
        cands = [t for t in txs
                 if t.key not in taken and (t.amount > 0) == (row.amount > 0)
                 and abs(delta_days(t.day, row.day)) <= MATCH_WINDOW_DAYS]
        if len(cands) < 2:
            continue
        idx = _find_subset([t.amount for t in cands], row.amount)
        if idx is None:
            continue
        members = sorted((cands[i] for i in idx), key=lambda t: (t.day, t.id8))
        for m in members:
            taken.add(m.key)
        out[row.key] = members
    return out


def find_splits(txs: list[AppTx], rows: list[PdfRow]) -> dict[str, list[PdfRow]]:
    """1 tx de la app → N filas PDF (p.ej. 1 compra ML → splits por destinatario)."""
    out: dict[str, list[PdfRow]] = {}
    taken: set[tuple[str, str, int]] = set()
    for tx in sorted(txs, key=lambda t: (t.day, t.id8)):
        cands = [r for r in rows
                 if r.key not in taken and (r.amount > 0) == (tx.amount > 0)
                 and abs(delta_days(r.day, tx.day)) <= MATCH_WINDOW_DAYS]
        if len(cands) < 2:
            continue
        idx = _find_subset([r.amount for r in cands], tx.amount)
        if idx is None:
            continue
        members = sorted((cands[i] for i in idx), key=lambda r: (r.slug, r.section, r.index))
        for m in members:
            taken.add(m.key)
        out[tx.key] = members
    return out


# ---------------------------------------------------------------------------
# Clasificación por fila PDF
# ---------------------------------------------------------------------------

def classify_rows(rows: list[PdfRow], assigned_row: dict, aggregates: dict,
                  splits: dict, txs_by_key: dict[str, AppTx],
                  ambiguous: dict[str, list[PdfRow]],
                  free_txs: list[AppTx]) -> tuple[list[Finding], set[str]]:
    """Clase por fila PDF. Devuelve hallazgos y las txs consumidas por
    amount_mismatch (para no reutilizarlas en otro estado)."""
    row_to_txs: dict[tuple[str, str, int], list[AppTx]] = {}
    for row_key, tx in assigned_row.items():
        row_to_txs.setdefault(row_key, []).append(tx)
    for row_key, members in aggregates.items():
        row_to_txs.setdefault(row_key, []).extend(members)
    for tx_key, members in splits.items():
        for r in members:
            row_to_txs.setdefault(r.key, []).append(txs_by_key[tx_key])

    ambiguous_rows: dict[tuple[str, str, int], list[AppTx]] = {}
    for tx_key, group in ambiguous.items():
        for r in group:
            ambiguous_rows.setdefault(r.key, []).append(txs_by_key[tx_key])

    findings: list[Finding] = []
    used_by_mismatch: set[str] = set()
    split_row_keys = {r.key for members in splits.values() for r in members}

    for row in rows:
        matched = row_to_txs.get(row.key)
        if matched:
            matched = sorted(matched, key=lambda t: (t.day, t.id8))
            dd = min(abs(delta_days(t.day, row.day)) for t in matched)
            delta_amt = cents(sum((abs(t.amount) for t in matched), ZERO)) - cents(abs(row.amount))
            if row.key in aggregates:
                cls = "match_aggregate"
            elif row.key in split_row_keys:
                cls = "match_split"
            else:
                cls = "match" if dd == 0 else "date_offset"
            findings.append(Finding(cls, row, matched, dd, delta_amt))
            continue
        if row.key in ambiguous_rows:
            findings.append(Finding("ambiguous", row, ambiguous_rows[row.key],
                                    detail="dos filas idénticas reclaman la misma tx"))
            continue
        # amount_mismatch: misma ventana ±3d, mismo signo y merchant-like (Jaccard ≥0.5).
        best: tuple[tuple[Decimal, int, str], AppTx] | None = None
        for t in free_txs:
            if t.key in used_by_mismatch:
                continue
            dd = abs(delta_days(t.day, row.day))
            if dd > MATCH_WINDOW_DAYS or (t.amount > 0) != (row.amount > 0):
                continue
            sim = jaccard(t.tokens, normalize_tokens(row.description))
            if sim < AMOUNT_MISMATCH_JACCARD:
                continue
            k = (sim, -dd, t.id8)
            if best is None or k > best[0]:
                best = (k, t)
        if best is not None:
            t = best[1]
            used_by_mismatch.add(t.key)
            findings.append(Finding(
                "amount_mismatch", row, [t], abs(delta_days(t.day, row.day)),
                cents(abs(t.amount)) - cents(abs(row.amount)),
                f"jaccard {best[0][0]}"))
            continue
        findings.append(Finding("pdf_only", row))

    findings.sort(key=lambda f: (f.row.slug, f.row.section, f.row.index))
    return findings, used_by_mismatch


# ---------------------------------------------------------------------------
# bundle_only: txs de la app sin fila, dentro de una ventana de ciclo
# ---------------------------------------------------------------------------

def cycle_for(day: date, account: str, statements: list[Statement]) -> str | None:
    """Ciclo al que pertenece la fecha: contenido exacto; si cae en el borde
    (±3d) de un ciclo adyacente, el más cercano; None fuera de toda ventana."""
    same = [s for s in statements if s.account == account]
    inside = [s for s in same if s.period_start <= day <= s.period_end]
    if inside:
        return inside[0].slug
    near = [s for s in same
            if s.period_start - timedelta(days=MATCH_WINDOW_DAYS) <= day
            <= s.period_end + timedelta(days=MATCH_WINDOW_DAYS)]
    if near:
        return min(near, key=lambda s: min(abs(delta_days(day, s.period_start)),
                                           abs(delta_days(day, s.period_end)))).slug
    return None


def bundle_only_txs(txs: list[AppTx], statements: list[Statement]) -> dict[str, list[AppTx]]:
    out: dict[str, list[AppTx]] = {}
    for t in txs:
        slug = cycle_for(t.day, t.account, statements)
        if slug is not None:
            out.setdefault(slug, []).append(t)
    for lst in out.values():
        lst.sort(key=lambda t: (t.day, t.id8))
    return out


# ---------------------------------------------------------------------------
# Checkpoints: campos de resumen y residuales
# ---------------------------------------------------------------------------

# summary del statement → claves posibles en checkpoints.json (platinum usa
# nombres "Billed", gold no; se toma la primera presente).
CHECKPOINT_FIELD_MAP: dict[str, tuple[str, ...]] = {
    "opening": ("openingBalance", "openingBilledBalance"),
    "paymentsAndCredits": ("paymentsAndCredits",),
    "newCharges": ("newCharges", "newBilledCharges"),
    "closing": ("closingBalance", "closingBilledBalance"),
}


def field_mismatches(stmt: Statement, checkpoint: dict[str, str] | None) -> list[dict[str, str]]:
    if checkpoint is None:
        return [{"field": "*", "statement_value": "", "checkpoint_value": "",
                 "delta": "", "detail": "sin checkpoint para este ciclo"}]
    out: list[dict[str, str]] = []
    for sum_key, cp_keys in CHECKPOINT_FIELD_MAP.items():
        val = stmt.summary.get(sum_key)
        if val is None:
            continue
        cp_val = next((checkpoint[k] for k in cp_keys if k in checkpoint), None)
        if cp_val is None:
            continue
        d_stmt, d_cp = to_decimal(val), to_decimal(cp_val)
        if cents(d_stmt) != cents(d_cp):
            out.append({"field": sum_key, "statement_value": money_str(d_stmt),
                        "checkpoint_value": money_str(d_cp),
                        "delta": money_str(d_stmt - d_cp), "detail": ""})
    return out


def checkpoint_residual(findings: list[Finding],
                        checkpoint: dict[str, str] | None) -> dict[str, str | None]:
    """Σ(cargos app asignados al ciclo) − newCharges del checkpoint."""
    matched_charges = sum((abs(t.amount) for f in findings
                           if f.row.amount < 0 and f.cls in MATCHED_CLASSES
                           for t in f.txs), ZERO)
    cp_new = None
    if checkpoint:
        cp_new = next((checkpoint[k] for k in ("newCharges", "newBilledCharges")
                       if k in checkpoint), None)
    residual = (cents(matched_charges) - cents(to_decimal(cp_new))) if cp_new is not None else None
    return {"matched_charges": money_str(matched_charges), "new_charges": cp_new,
            "residual": money_str(residual) if residual is not None else None}


# ---------------------------------------------------------------------------
# Auditoría de pagos (--payments-audit)
# ---------------------------------------------------------------------------

def _leg(t: AnyTx) -> dict[str, Any]:
    return {"id": t.id8, "account": t.account_label, "date": t.day.isoformat(),
            "amount": money_str(t.amount), "description": t.description[:60],
            "transfer": t.is_transfer}


def audit_payment(stmt: Statement, payment: dict[str, Any], all_txs: list[AnyTx],
                  targets: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Cadena funding→banco→tarjeta de un pago del estado (±2 días, monto exacto)."""
    amt = cents(to_decimal(payment.get("amount", "0")))
    day = parse_day(payment.get("date")) or stmt.period_end
    card_account_id = targets.get(stmt.account, {}).get("id")
    legs = [t for t in all_txs
            if cents(abs(t.amount)) == amt and abs(delta_days(t.day, day)) <= PAYMENT_WINDOW_DAYS]
    card = [t for t in legs if t.account_id == card_account_id and t.amount > 0]
    outs = [t for t in legs if t.amount < 0 and t.account_id != card_account_id]
    ins = [t for t in legs if t.amount > 0 and t.account_id != card_account_id]

    # Banco = la salida que comparte transferGroupID con el recibo de la tarjeta.
    card_groups = {c.transfer_group for c in card if c.transfer_group}
    bank = [t for t in outs if card_groups and t.transfer_group in card_groups] or outs
    # Funding = ingreso a la cuenta del banco previo a la salida (±2d).
    funding = [i for i in ins for b in bank
               if i.account_id == b.account_id and 0 <= delta_days(b.day, i.day) <= PAYMENT_WINDOW_DAYS]

    if not legs:
        status = "sin_match_bancario"
    elif card and bank:
        status = "cadena_completa" if funding else "cadena_banco_tarjeta"
    else:
        status = "cadena_parcial"
    used = {t.id8 for t in funding + bank + card}
    return {
        "statement": stmt.slug,
        "payment_date": payment.get("date"),
        "payment_amount": money_str(amt),
        "label": payment.get("label", ""),
        "status": status,
        "chain": ([{"role": "funding", **_leg(i)} for i in funding]
                  + [{"role": "banco", **_leg(b)} for b in bank]
                  + [{"role": "tarjeta", **_leg(c)} for c in card]),
        "other_legs": [{"role": "otro", **_leg(t)} for t in legs if t.id8 not in used],
    }


def detect_double_exits(all_txs: list[AnyTx], targets: dict[str, dict[str, Any]],
                        statements: list[Statement]) -> list[dict[str, Any]]:
    """Dos salidas del MISMO monto en la MISMA cuenta dentro de ±2 días
    (posible pago duplicado). Se excluyen las tarjetas Amex reconciliadas
    (ahí repetir monto es normal: compras) y solo se mira el periodo cubierto
    por la evidencia ±2d — el resto del historial del bundle no es objeto de
    esta reconciliación. No deduplica: solo reporta ids."""
    excluded = {acc["id"] for acc in targets.values()}
    lo = min(s.period_start for s in statements) - timedelta(days=PAYMENT_WINDOW_DAYS)
    hi = max(s.period_end for s in statements) + timedelta(days=PAYMENT_WINDOW_DAYS)
    by_amount: dict[Decimal, list[AnyTx]] = {}
    for t in all_txs:
        if t.amount < 0 and t.account_id not in excluded and lo <= t.day <= hi:
            by_amount.setdefault(cents(abs(t.amount)), []).append(t)
    out: list[dict[str, Any]] = []
    for amt in sorted(by_amount):
        group = sorted(by_amount[amt], key=lambda t: (t.day, t.id8))
        for a, b in itertools.combinations(group, 2):
            dd = delta_days(b.day, a.day)
            if 0 <= dd <= PAYMENT_WINDOW_DAYS and a.account_id == b.account_id:
                out.append({"amount": money_str(amt), "delta_days": dd,
                            "ids": [a.id8, b.id8], "account": a.account_label,
                            "dates": [a.day.isoformat(), b.day.isoformat()]})
    return out


# ---------------------------------------------------------------------------
# Salidas
# ---------------------------------------------------------------------------

def _tx_json(t: AppTx) -> dict[str, str]:
    return {"id": t.id8, "amount": money_str(t.amount),
            "postedAt": t.day.isoformat(), "description": t.description[:80]}


def statement_json(stmt: Statement, findings: list[Finding], b_only: list[AppTx],
                   ambiguous: list[AppTx], checkpoint: dict[str, str] | None) -> dict[str, Any]:
    counts: dict[str, int] = {}
    jfindings = []
    for f in findings:
        counts[f.cls] = counts.get(f.cls, 0) + 1
        pdf = {"section": f.row.section, "page": f.row.page, "index": f.row.index,
               "date": f.row.day.isoformat(), "description": f.row.description,
               "amount": money_str(f.row.amount), "file": f.row.file}
        if f.row.note:
            pdf["note"] = f.row.note
        jfindings.append({
            "class": f.cls, "pdf": pdf, "txs": [_tx_json(t) for t in f.txs],
            "delta_days": f.delta_days,
            "delta_amount": money_str(f.delta_amount) if f.delta_amount is not None else None,
            "detail": f.detail or None,
        })
    counts["bundle_only"] = len(b_only)
    return {
        "slug": stmt.slug, "account": stmt.account,
        "periodStart": stmt.period_start.isoformat(),
        "periodEnd": stmt.period_end.isoformat(),
        "rows_total": len(stmt.rows), "counts": counts, "findings": jfindings,
        "bundle_only": [_tx_json(t) for t in b_only],
        "ambiguous_txs": [_tx_json(t) for t in ambiguous],
        "field_mismatches": field_mismatches(stmt, checkpoint),
        "checkpoint_residual": checkpoint_residual(findings, checkpoint),
    }


def write_markdown(path: Path, jstatements: list[dict[str, Any]],
                   payments_audit: dict[str, Any] | None) -> None:
    lines: list[str] = ["# Reconciliación estados PDF ↔ bundle", ""]
    for j in jstatements:
        lines.append(f"## {j['slug']} — {j['account']} ({j['periodStart']} → {j['periodEnd']})")
        lines.append("")
        lines.append("Resumen: " + ", ".join(f"{k}={v}" for k, v in sorted(j["counts"].items())))
        lines.append("")
        lines.append("| fila PDF | tx app | clase | Δd | Δmonto |")
        lines.append("|---|---|---|---|---|")
        for f in j["findings"]:
            pdf = (f"{f['pdf']['date']} {f['pdf']['description'][:38]} "
                   f"{f['pdf']['amount']} ({f['pdf']['section']} p{f['pdf']['page']})")
            txs = "; ".join(f"{t['id']} {t['postedAt']} {t['amount']}" for t in f["txs"]) or "—"
            dd = f["delta_days"] if f["delta_days"] is not None else "—"
            # en splits el Δ por fila es el resto del grupo, no un error: "—"
            da = ("—" if f["class"] == "match_split"
                  else f["delta_amount"] if f["delta_amount"] is not None else "—")
            lines.append(f"| {pdf} | {txs} | {f['class']} | {dd} | {da} |")
        if j["bundle_only"]:
            lines.append("")
            lines.append("Txs de la app sin fila PDF en este ciclo (bundle_only):")
            lines.append("")
            lines.append("| tx app | fecha | monto | descripción |")
            lines.append("|---|---|---|---|")
            for t in j["bundle_only"]:
                lines.append(f"| {t['id']} | {t['postedAt']} | {t['amount']} | {t['description'][:40]} |")
        for m in j["field_mismatches"]:
            if m["field"] == "*":
                lines.append(f"\n- ⚠ {m['detail']}")
            else:
                lines.append(f"\n- ⚠ statement_field_mismatch {m['field']}: statement "
                             f"{m['statement_value']} vs checkpoint {m['checkpoint_value']} "
                             f"(Δ {m['delta']})")
        r = j["checkpoint_residual"]
        if r["residual"] is not None:
            lines.append(f"\n- checkpoint_residual: cargos asignados {r['matched_charges']} "
                         f"vs newCharges {r['new_charges']} → Δ {r['residual']}")
        lines.append("")
    if payments_audit is not None:
        lines.append("## Auditoría de pagos")
        lines.append("")
        for c in payments_audit["chains"]:
            chain = " → ".join(f"{leg['role']}:{leg['id']}({leg['account']}, {leg['date']}, "
                               f"{leg['amount']})" for leg in c["chain"]) or "—"
            lines.append(f"- {c['statement']} pago {c['payment_date']} {c['payment_amount']}: "
                         f"**{c['status']}** {chain}")
        for d in payments_audit["double_exits"]:
            lines.append(f"- ⚠ doble_salida_posible {d['amount']} en {d['account']} "
                         f"({d['dates'][0]} y {d['dates'][1]}, Δ{d['delta_days']}d) "
                         f"ids {'+'.join(d['ids'])}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Orquestación
# ---------------------------------------------------------------------------

def run(args: argparse.Namespace) -> int:
    load = _load_skill_module()
    ds = load.load_dataset(Path(args.bundle))

    targets = resolve_target_accounts(ds["accounts"])
    missing = [t for t in ("platinum", "gold") if t not in targets]
    if missing:
        print(f"ERROR: no pude resolver las cuentas Amex {missing} por "
              f"institution/nickname en el bundle", file=sys.stderr)
        return 2

    txs = load_app_transactions(ds, targets, parse_day(args.as_of))
    txs_by_key = {t.key: t for t in txs}
    statements = load_statements(Path(args.evidence))
    checkpoints = load_checkpoints(Path(args.checkpoints))
    all_rows = [r for s in statements for r in s.rows]

    # 1) matching 1:1 global (los ciclos se pisan: ventana ±3d resuelve).
    assigned_tx, assigned_row, ambiguous = match_global(txs, all_rows)

    # 2) agregaciones N:1 / 1:N sobre lo no asignado.
    claimed_rows = set(assigned_row) | {r.key for g in ambiguous.values() for r in g}
    unmatched_rows = [r for r in all_rows if r.key not in claimed_rows]
    unmatched_txs = [t for t in txs if t.key not in assigned_tx and t.key not in ambiguous]
    aggregates = find_aggregates(unmatched_rows, unmatched_txs)
    agg_tx_keys = {m.key for ms in aggregates.values() for m in ms}
    splits = find_splits([t for t in unmatched_txs if t.key not in agg_tx_keys],
                         [r for r in unmatched_rows if r.key not in aggregates])

    # 3) clasificación por fila (amount_mismatch consume txs libres en orden).
    claimed_tx_keys = (set(assigned_tx) | agg_tx_keys | set(splits))
    free_txs = [t for t in txs if t.key not in claimed_tx_keys and t.key not in ambiguous]
    stmt_findings: dict[str, list[Finding]] = {}
    for stmt in statements:
        f_rows, used = classify_rows(stmt.rows, assigned_row, aggregates, splits,
                                     txs_by_key, ambiguous, free_txs)
        stmt_findings[stmt.slug] = f_rows
        free_txs = [t for t in free_txs if t.key not in used]

    # 4) auditoría de pagos (opcional). Los recibos de la tarjeta que una
    # cadena reconcilia contra un pago del estado no deben volver a aparecer
    # como bundle_only: ya están reconciliados (contra el pago, no contra una
    # fila). Sin --payments-audit sí quedan visibles como bundle_only.
    payments_audit = None
    reconciled_receipts: set[str] = set()
    if args.payments_audit:
        all_txs = load_all_transactions(ds)
        chains = [audit_payment(stmt, p, all_txs, targets)
                  for stmt in statements for p in stmt.payments]
        payments_audit = {
            "chains": chains,
            "double_exits": detect_double_exits(all_txs, targets, statements),
        }
        reconciled_receipts = {leg["id"] for c in chains for leg in c["chain"]
                               if leg["role"] == "tarjeta"}
    free_for_bundle = [t for t in free_txs if t.id8 not in reconciled_receipts]

    # bundle_only: txs no reclamadas por nadie (las consumidas por
    # amount_mismatch se reportan del lado de la fila), dentro de una
    # ventana de ciclo.
    b_only = bundle_only_txs(free_for_bundle, statements)

    # ambiguous txs atribuidas al estado cuyas filas reclaman (sin duplicar).
    ambiguous_by_stmt: dict[str, dict[str, AppTx]] = {}
    for tx_key in sorted(ambiguous):
        for r in ambiguous[tx_key]:
            ambiguous_by_stmt.setdefault(r.slug, {})[tx_key] = txs_by_key[tx_key]

    jstatements = [statement_json(stmt, stmt_findings[stmt.slug],
                                  b_only.get(stmt.slug, []),
                                  sorted(ambiguous_by_stmt.get(stmt.slug, {}).values(),
                                         key=lambda t: (t.day, t.id8)),
                                  checkpoints.get(stmt.slug))
                   for stmt in statements]

    # 5) salidas deterministas.
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    diff = {
        "meta": {"bundle": str(Path(args.bundle)), "evidence": str(Path(args.evidence)),
                 "checkpoints": str(Path(args.checkpoints)), "as_of": args.as_of,
                 "match_window_days": MATCH_WINDOW_DAYS,
                 "agg_tolerance": str(AGG_TOLERANCE)},
        "accounts": {name: {"id": acc["id"], "institution": acc.get("institution", ""),
                            "nickname": acc.get("nickname", "")}
                     for name, acc in sorted(targets.items())},
        "statements": jstatements,
        **({"payments_audit": payments_audit} if payments_audit is not None else {}),
    }
    (out_dir / "reconciliation-diff.json").write_text(
        json.dumps(diff, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    write_markdown(out_dir / "reconciliation-tables.md", jstatements, payments_audit)

    tot: dict[str, int] = {}
    for j in jstatements:
        for k, v in j["counts"].items():
            tot[k] = tot.get(k, 0) + v
    print(f"OK {len(statements)} estados · " +
          " ".join(f"{k}={v}" for k, v in sorted(tot.items())) + f" · salidas en {out_dir}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--bundle", required=True, help="ruta al .ftbackup (solo lectura)")
    p.add_argument("--evidence", required=True, help="dir con *.statement.json")
    p.add_argument("--checkpoints", required=True, help="checkpoints.json")
    p.add_argument("--out", required=True, help="dir de salida")
    p.add_argument("--payments-audit", action="store_true",
                   help="auditar pagos: cadena funding→banco→tarjeta y dobles salidas")
    p.add_argument("--as-of", default=None, help="YYYY-MM-DD: ignora txs posteriores")
    args = p.parse_args(argv)
    for name in ("bundle", "evidence", "checkpoints"):
        if not Path(getattr(args, name)).exists():
            print(f"ERROR: no existe --{name} {getattr(args, name)}", file=sys.stderr)
            return 2
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
