"""Import confirmed AnalisisGastos classifications keyed by Mercado Pago movement id."""

import csv
import re
import sqlite3
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .settlements import KINDS, normalize

CONFIRMED_TOKENS = {"1", "true", "yes", "y", "si", "sí", "s", "confirmed", "confirmada", "confirmado"}
PREFERRED_TABLES = ("movements", "movimientos", "classifications", "clasificaciones")
KIND_ALIASES = {
    "purchase": "purchase", "compra": "purchase",
    "withdrawal": "withdrawal", "retiro": "withdrawal", "extraccion": "withdrawal",
    "refund": "refund", "devolucion": "refund",
    "other": "other", "otro": "other",
    "transfer": "transfer", "transferencia": "transfer",
    "transfer_in": "transfer_in",
    "transfer_out": "transfer_out",
    "yield": "yield", "rendimiento": "yield",
    "fee": "fee", "comision": "fee",
    "loan": "loan", "prestamo": "loan",
    "card_payment": "card_payment", "tarjeta": "card_payment",
    "reimbursement": "other", "reintegro": "other", "reembolso": "other",
}
IMPACT_ALIASES = {
    "none": "none", "no": "none", "false": "none", "null": "none", "ninguno": "none",
    "expense": "expense", "gasto": "expense",
    "reduces_expense": "reduces_expense", "reduce_expense": "reduces_expense",
    "pending": "pending", "pendiente": "pending",
}
INCOME_ALIASES = {
    "": "", "none": "none", "no": "none", "false": "none", "0": "none", "null": "none", "ninguno": "none",
    "income": "income", "true": "income", "1": "income", "yes": "income", "si": "income", "sí": "income",
    "ingreso": "income", "ordinary": "income",
    "reimbursement": "reimbursement", "reintegro": "reimbursement", "reembolso": "reimbursement",
    "reduces_income": "reduces_income",
}


@dataclass(frozen=True)
class ExternalClassification:
    source: str
    kind: str
    category: str
    spending_impact: str | None
    income_impact: str | None
    line: int

    def same_values(self, other):
        return (self.source, self.kind, self.category, self.spending_impact, self.income_impact) == (
            other.source, other.kind, other.category, other.spending_impact, other.income_impact)


@dataclass(frozen=True)
class ClassificationBatch:
    rows: tuple
    strict_unknown: bool


def configured_ag_path(home):
    """Return the AnalisisGastos file from ag.toml, or None when sync should not import."""
    config = Path(home) / "ag.toml"
    if not config.is_file():
        return None
    with config.open("rb") as stream:
        data = tomllib.load(stream)
    section = data.get("analisis_gastos")
    raw = section.get("path") if isinstance(section, dict) else None
    raw = raw or data.get("path")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Expected a path in ag.toml.")
    candidate = Path(raw.strip()).expanduser()
    if not candidate.is_absolute():
        candidate = config.parent / candidate
    return candidate


def load_classification_file(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"Classification file not found: {path}")
    if path.read_bytes()[:16].startswith(b"SQLite format 3"):
        return _build_batch(_sqlite_records(path), strict_unknown=False)
    return _read_csv(path)


def _pick(mapping, options):
    for option in options:
        if option in mapping:
            return mapping[option]
    return None


def _ident(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError("Unsupported column name in AnalisisGastos.")
    return name


def _confirmed(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    return str(value).strip().casefold() in CONFIRMED_TOKENS


def _kind(value):
    folded = normalize(str(value))
    kind = KIND_ALIASES.get(folded)
    if kind not in KINDS:
        raise ValueError(f"Unknown classification kind {value!r}.")
    hint = "reimbursement" if folded in {"reimbursement", "reintegro", "reembolso"} else ""
    return kind, hint


def _impact(value):
    if value is None or not str(value).strip():
        return ""
    token = str(value).strip().casefold().replace("-", "_").replace(" ", "_")
    if token not in IMPACT_ALIASES:
        raise ValueError(f"Unknown impact_kind {value!r}.")
    return IMPACT_ALIASES[token]


def _income(value):
    if isinstance(value, bool):
        return "income" if value else "none"
    if isinstance(value, int) and not isinstance(value, bool):
        return "none" if value == 0 else "income" if value == 1 else INCOME_ALIASES.get(str(value), str(value))
    text = "" if value is None else str(value).strip().casefold()
    return INCOME_ALIASES.get(text, text)


def _parse_record(line, mapped, present, *, strict):
    if "confirmed" in present and not _confirmed(mapped.get("confirmed")):
        return None
    if "confirmed" not in present and "status" in present and str(mapped.get("status") or "").strip():
        if str(mapped["status"]).strip().casefold() not in CONFIRMED_TOKENS:
            return None
    source = str(mapped.get("source") or "").strip()
    raw_kind = str(mapped.get("kind") or "").strip()
    category = str(mapped.get("category") or "").strip()
    if not source or not raw_kind or not category:
        if strict:
            raise ValueError(f"Line {line}: expected a value in every column.")
        return None
    try:
        kind, income_hint = _kind(raw_kind)
        impact = _impact(mapped.get("impact")) if "impact" in present else None
        income = _income(mapped.get("income")) if "income" in present else None
    except ValueError as exc:
        raise ValueError(f"Line {line}: {exc}") from exc
    if impact == "pending":
        return None
    if income_hint and not income:
        income = income_hint
    return ExternalClassification(source, kind, category, impact, income, line)


def _build_batch(records, *, strict_unknown):
    seen = {}
    rows = []
    for line, mapped, present in records:
        item = _parse_record(line, mapped, present, strict=strict_unknown)
        if item is None:
            continue
        prior = seen.get(item.source)
        if prior is not None:
            if not prior.same_values(item):
                raise ValueError(f"Line {line}: conflicting classifications for the same source ID.")
            continue
        seen[item.source] = item
        rows.append(item)
    return ClassificationBatch(tuple(rows), strict_unknown)


def _read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        sample = stream.readline()
        if not sample.strip():
            return ClassificationBatch((), False)
        delimiter = ";" if sample.count(";") > sample.count(",") else ","
        stream.seek(0)
        reader = csv.DictReader(stream, delimiter=delimiter, strict=True)
        headers = {(name or "").strip().casefold(): name for name in (reader.fieldnames or [])}
        if None in (reader.fieldnames or []) or "" in headers:
            raise ValueError("Expected source_id,kind,category headers.")
        legacy = set(headers) == {"source_id", "kind", "category"}
        selected = {
            "source": _pick(headers, ("source_movement_id", "source_id")),
            "kind": _pick(headers, ("classification", "kind", "clasificacion")),
            "category": _pick(headers, ("category", "categoria")),
        }
        if not all(selected.values()):
            raise ValueError("Expected source_id,kind,category headers.")
        optional = {
            "impact": ("impact_kind", "spending_impact", "impacto"),
            "income": ("ordinary_income_impact", "income_impact"),
            "confirmed": ("confirmed", "confirmado", "is_confirmed"),
            "status": ("status", "estado", "review_status"),
        }
        for key, options in optional.items():
            column = _pick(headers, options)
            if column and not (key == "status" and "confirmed" in selected):
                selected[key] = column
        records = []
        for record in reader:
            if None in record or any(value is None for value in record.values()):
                raise ValueError(f"Line {reader.line_num}: expected a value in every column.")
            if all(not str(value).strip() for value in record.values()):
                continue
            mapped = {key: record[column] for key, column in selected.items()}
            records.append((reader.line_num, mapped, set(selected)))
    return _build_batch(records, strict_unknown=legacy)


def _sqlite_records(path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        found = []
        for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"):
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                continue
            columns = {row["name"].casefold(): row["name"]
                       for row in connection.execute(f"PRAGMA table_info({_ident(name)})")}
            selected = {
                "source": _pick(columns, ("source_movement_id", "source_id")),
                "kind": _pick(columns, ("classification", "kind", "clasificacion")),
                "category": _pick(columns, ("category", "categoria")),
            }
            if all(selected.values()):
                found.append((name, columns, selected))
        if not found:
            raise ValueError("No AnalisisGastos table with a movement id, classification and category.")
        found.sort(key=lambda item: (PREFERRED_TABLES.index(item[0].casefold())
                                    if item[0].casefold() in PREFERRED_TABLES else len(PREFERRED_TABLES)))
        if found[0][0].casefold() not in PREFERRED_TABLES and len(found) > 1:
            raise ValueError("Several tables look like classifications. Import one CSV or expose a single movements table.")
        name, columns, selected = found[0]
        for key, options in (
            ("impact", ("impact_kind", "spending_impact", "impacto")),
            ("income", ("ordinary_income_impact", "income_impact")),
            ("confirmed", ("confirmed", "confirmado", "is_confirmed")),
            ("status", ("status", "estado", "review_status")),
        ):
            column = _pick(columns, options)
            if column and not (key == "status" and "confirmed" in selected):
                selected[key] = column
        query = "SELECT " + ", ".join(_ident(column) for column in dict.fromkeys(selected.values()))
        query += f" FROM {_ident(name)}"
        records = []
        for line, record in enumerate(connection.execute(query), start=1):
            mapped = {key: record[column] for key, column in selected.items()}
            records.append((line, mapped, set(selected)))
        return records
    finally:
        connection.close()
