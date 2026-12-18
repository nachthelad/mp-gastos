"""Local ledger. Monetary columns hold integer cents."""

import csv
import sqlite3
from collections import Counter
from contextlib import contextmanager

from .ag import ClassificationBatch, configured_ag_path, load_classification_file
from .settlements import (DEFAULT_RULES, DETAIL_FIELDS, KINDS, _classify_values, _compile_rules,
                          _parse_report_records, cents, classify, currency, local_date, month_end,
                          movement_identity, parse_report)

MONTHLY, DAILY = 1, 2
_SQLITE_MAX_VARS = 30000 if sqlite3.sqlite_version_info >= (3, 32, 0) else 900
_IN_CHUNK = min(10000, _SQLITE_MAX_VARS)
_INSERT_CHUNK = min(1000, _SQLITE_MAX_VARS // 17)
_REC_DETAIL_IDX = {
    "description": (6, 1),
    "external_reference": (7, 2),
    "payment_method_type": (8, 3),
    "counterparty": (9, 4),
    "impact_kind": (10, 5),
}
_MOVEMENTS_INSERT_PREFIX = (
    "INSERT INTO movements(identity,source,date,event,amount,currency,description,external_reference,"
    "payment_method_type,counterparty,impact_kind,report_origin,kind,category,reviewed,"
    "spending_impact,income_impact) VALUES "
)
_MOVEMENTS_ROW_PLACEHOLDER = "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
_MOVEMENTS_UPDATE_SQL = (
    "UPDATE movements SET description=?, external_reference=?, payment_method_type=?, "
    "counterparty=?, impact_kind=?, report_origin=?, kind=?, category=?, reviewed=?, "
    "spending_impact=?, income_impact=? WHERE identity=?"
)
MONTHLY_REPORTS = """
CREATE TABLE IF NOT EXISTS monthly_reports (month TEXT PRIMARY KEY, end_at TEXT NOT NULL);
"""
IMPORTED_CLASSIFICATIONS = """
CREATE TABLE IF NOT EXISTS imported_classifications (
    source TEXT PRIMARY KEY, kind TEXT NOT NULL, category TEXT NOT NULL,
    spending_impact TEXT NOT NULL DEFAULT '', income_impact TEXT NOT NULL DEFAULT ''
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (slot INTEGER PRIMARY KEY CHECK(slot=1), payer TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    month TEXT PRIMARY KEY, task TEXT NOT NULL, end_at TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS movements (
    id INTEGER PRIMARY KEY, identity TEXT UNIQUE NOT NULL, source TEXT NOT NULL, date TEXT NOT NULL,
    event TEXT NOT NULL, amount INTEGER NOT NULL, currency TEXT NOT NULL, description TEXT NOT NULL,
    kind TEXT, category TEXT, reviewed INTEGER NOT NULL DEFAULT 0,
    external_reference TEXT NOT NULL DEFAULT '', payment_method_type TEXT NOT NULL DEFAULT '',
    counterparty TEXT NOT NULL DEFAULT '', impact_kind TEXT NOT NULL DEFAULT '',
    report_origin INTEGER NOT NULL DEFAULT 0,
    spending_impact TEXT NOT NULL DEFAULT '', income_impact TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS movement_source ON movements(source);
CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY, date TEXT NOT NULL, issuer TEXT NOT NULL, currency TEXT NOT NULL,
    paid INTEGER, description TEXT NOT NULL, method TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS statement_lines (
    reference TEXT PRIMARY KEY, payment TEXT NOT NULL REFERENCES cards(id),
    amount INTEGER NOT NULL CHECK(amount > 0), currency TEXT NOT NULL
);
""" + MONTHLY_REPORTS + IMPORTED_CLASSIFICATIONS


def initialize(home):
    home.mkdir(parents=True, exist_ok=True)
    try:
        with (home / "rules.toml").open("x", encoding="utf-8") as stream:
            stream.write(DEFAULT_RULES.read_text(encoding="utf-8"))
    except FileExistsError:
        pass
    with database(home, create=True) as db:
        db.executescript(SCHEMA)


@contextmanager
def database(home, *, create=False):
    path = home / "ledger.sqlite3"
    if not create and not path.is_file():
        raise ValueError("Run mp-gastos init first.")
    db = sqlite3.connect(path, timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA cache_size=-16000")
    db.execute("PRAGMA temp_store=MEMORY")
    try:
        with db:
            _upgrade_movements(db)
            if not create:
                db.execute(IMPORTED_CLASSIFICATIONS)
            _ensure_impact_columns(db)
            yield db
    finally:
        db.close()


def _upgrade_movements(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(movements)")}
    if not columns or "report_origin" in columns:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if any(row["name"] == "report_origin" for row in db.execute("PRAGMA table_info(movements)")):
            return
        for field in DETAIL_FIELDS[1:]:
            db.execute(f"ALTER TABLE movements ADD COLUMN {field} TEXT NOT NULL DEFAULT ''")
        db.execute("ALTER TABLE movements ADD COLUMN report_origin INTEGER NOT NULL DEFAULT 0")
        db.execute(MONTHLY_REPORTS)
        occurrences = Counter()
        db.execute("UPDATE movements SET identity='legacy:' || id")
        db.executemany("UPDATE movements SET identity=? WHERE id=?", (
            (movement_identity(row, occurrences), row["id"]) for row in db.execute(
                "SELECT id,source,date,event,amount,currency FROM movements ORDER BY id")
        ))


def _ensure_impact_columns(db):
    def names(table):
        return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}

    movement_cols = names("movements")
    if movement_cols:
        for column in ("spending_impact", "income_impact"):
            if column not in movement_cols:
                db.execute(f"ALTER TABLE movements ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
    imported_cols = names("imported_classifications")
    if imported_cols:
        for column in ("spending_impact", "income_impact"):
            if column not in imported_cols:
                db.execute(
                    f"ALTER TABLE imported_classifications ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")


def _fetch_existing_chunk(cur, identities):
    placeholders = ",".join("?" * len(identities))
    return {
        row[0]: row
        for row in cur.execute(
            "SELECT identity,description,external_reference,payment_method_type,counterparty,"
            "impact_kind,report_origin,kind,category,reviewed,spending_impact,income_impact "
            f"FROM movements WHERE identity IN ({placeholders})",
            identities,
        )
    }


def _fetch_imported_chunk(cur, sources):
    placeholders = ",".join("?" * len(sources))
    return {
        row[0]: row
        for row in cur.execute(
            "SELECT source,kind,category,spending_impact,income_impact "
            f"FROM imported_classifications WHERE source IN ({placeholders})",
            sources,
        )
    }


def _fetch_existing_movements(db, identities):
    if not identities:
        return {}
    cur = db.cursor()
    cur.row_factory = None
    if cur.execute("SELECT 1 FROM movements LIMIT 1").fetchone() is None:
        return {}
    result = {}
    for start in range(0, len(identities), _IN_CHUNK):
        result.update(_fetch_existing_chunk(cur, identities[start:start + _IN_CHUNK]))
    return result


def import_report(db, payload, rules):
    import_reports(db, (payload,), rules)


def import_reports(db, payloads, rules, *, daily=(), daily_month=None, monthly_end=None, enrich=None,
                   _after_write=None):
    if monthly_end is None:
        coverage = {}
    else:
        end = local_date(monthly_end)
        coverage = {end.strftime("%Y-%m"): end.isoformat()}
    months = set(coverage)
    movements = {}
    for reports, origin in ((daily, DAILY), (payloads, MONTHLY)):
        for payload in reports:
            for rec in _parse_report_records(payload):
                month = rec[2][:7]
                if origin == DAILY and daily_month is not None and month != daily_month:
                    continue
                months.add(month)
                if origin == MONTHLY and monthly_end is None and month not in coverage:
                    coverage[month] = month_end(local_date(rec[2])).isoformat()
                identity = rec[0]
                prior = movements.get(identity)
                if prior is not None:
                    if not rec[6]:
                        rec[6] = prior[6]
                    if not rec[7]:
                        rec[7] = prior[7]
                    if not rec[8]:
                        rec[8] = prior[8]
                    if not rec[9]:
                        rec[9] = prior[9]
                    if not rec[10]:
                        rec[10] = prior[10]
                    rec[11] = prior[11] | origin
                else:
                    rec[11] = origin
                movements[identity] = rec

    pre_existing = None
    pre_ver = None
    if enrich and movements:
        if any(not rec[9] or not rec[10] for rec in movements.values()):
            pre_ver = db.execute("PRAGMA data_version").fetchone()[0]
            pre_existing = _fetch_existing_movements(db, list(movements))
            for rec in movements.values():
                if not rec[9] or not rec[10]:
                    stored = pre_existing.get(rec[0])
                    if ((not rec[9] and (stored is None or not stored[4]))
                            or (not rec[10] and (stored is None or not stored[5]))):
                        for field, value in enrich(rec[1]).items():
                            idx = _REC_DETAIL_IDX.get(field)
                            if idx is not None:
                                ri, si = idx
                                rec[ri] = rec[ri] or (stored[si] if stored is not None else "") or value

    compiled = _compile_rules(rules) if movements else None
    records = list(movements.values())
    movements.clear()

    with db:
        db.execute("BEGIN IMMEDIATE")
        if coverage:
            cov_items = list(coverage.items())
            cov_placeholders = ",".join(["(?,?)"] * len(cov_items))
            db.execute(
                f"INSERT INTO monthly_reports(month,end_at) VALUES {cov_placeholders} "
                "ON CONFLICT(month) DO UPDATE SET end_at=excluded.end_at "
                "WHERE julianday(excluded.end_at) > julianday(monthly_reports.end_at)",
                [value for pair in cov_items for value in pair],
            )
        if records:
            cur = db.cursor()
            cur.row_factory = None
            reuse_pre = (
                pre_existing is not None
                and cur.execute("PRAGMA data_version").fetchone()[0] == pre_ver
            )
            if reuse_pre:
                has_existing = bool(pre_existing)
            else:
                pre_existing = None
                has_existing = cur.execute("SELECT 1 FROM movements LIMIT 1").fetchone() is not None
            has_imported = cur.execute("SELECT 1 FROM imported_classifications LIMIT 1").fetchone() is not None

            cls_cache = {}
            _classify = _classify_values
            full_insert_sql = None
            n_records = len(records)
            for start in range(0, n_records, _INSERT_CHUNK):
                end_idx = min(start + _INSERT_CHUNK, n_records)
                chunk = records[start:end_idx]
                records[start:end_idx] = [None] * (end_idx - start)

                if reuse_pre:
                    existing_map = pre_existing
                elif has_existing:
                    existing_map = _fetch_existing_chunk(cur, [r[0] for r in chunk])
                else:
                    existing_map = {}

                if has_imported:
                    src_list = list({r[1] for r in chunk if r[1]})
                    imported_map = _fetch_imported_chunk(cur, src_list) if src_list else {}
                else:
                    imported_map = {}

                _get_existing = existing_map.get
                _get_imported = imported_map.get
                to_insert_flat = []
                insert_count = 0
                to_update = []
                for rec in chunk:
                    identity, source, date, event, amount, code, desc, ext, pmt, cpty, imp, origin = rec
                    ex = _get_existing(identity)
                    if ex is not None:
                        if not desc:
                            desc = ex[1]
                        if not ext:
                            ext = ex[2]
                        if not pmt:
                            pmt = ex[3]
                        if not cpty:
                            cpty = ex[4]
                        if not imp:
                            imp = ex[5]
                        origin |= ex[6]
                    if ex is not None and ex[9]:
                        reviewed = 1
                        kind, category, spending_impact, income_impact = ex[7], ex[8], ex[10], ex[11]
                    else:
                        imported = _get_imported(source) if source else None
                        if imported is not None:
                            reviewed = 1
                            kind, category, spending_impact, income_impact = (
                                imported[1], imported[2], imported[3], imported[4]
                            )
                        else:
                            reviewed = 0
                            kind, category = _classify(
                                event, amount, date, desc, ext, pmt, cpty, imp, compiled, cls_cache
                            )
                            if ex is not None:
                                spending_impact, income_impact = ex[10], ex[11]
                            else:
                                spending_impact = income_impact = ""
                    if ex is None:
                        to_insert_flat.extend((
                            identity, source, date, event, amount, code, desc, ext, pmt, cpty, imp,
                            origin, kind, category, reviewed, spending_impact, income_impact,
                        ))
                        insert_count += 1
                    elif (desc, ext, pmt, cpty, imp, origin, kind, category, reviewed,
                          spending_impact, income_impact) != ex[1:]:
                        to_update.append((
                            desc, ext, pmt, cpty, imp, origin, kind, category, reviewed,
                            spending_impact, income_impact, identity,
                        ))
                if insert_count:
                    if insert_count == _INSERT_CHUNK:
                        if full_insert_sql is None:
                            full_insert_sql = (
                                _MOVEMENTS_INSERT_PREFIX
                                + ",".join([_MOVEMENTS_ROW_PLACEHOLDER] * _INSERT_CHUNK)
                            )
                        sql = full_insert_sql
                    else:
                        sql = _MOVEMENTS_INSERT_PREFIX + ",".join([_MOVEMENTS_ROW_PLACEHOLDER] * insert_count)
                    cur.execute(sql, to_insert_flat)
                if to_update:
                    cur.executemany(_MOVEMENTS_UPDATE_SQL, to_update)
        if _after_write is not None:
            _after_write(db)
    return months


def daily_gap_count(db, month):
    return db.execute("""
        SELECT count(*) FROM movements m JOIN monthly_reports r ON r.month=substr(m.date,1,7)
        WHERE r.month=? AND m.report_origin=? AND julianday(m.date) <= julianday(r.end_at)
    """, (month, DAILY)).fetchone()[0]


def reclassify(db, rules):
    compiled = _compile_rules(rules)
    cls_cache = {}
    with db:
        db.execute("BEGIN IMMEDIATE")
        cur = db.cursor()
        cur.row_factory = None
        updates = []
        for (row_id, event, amount, date, desc, ext, pmt, cpty, imp, old_kind, old_cat) in cur.execute(
            "SELECT id,event,amount,date,description,external_reference,payment_method_type,"
            "counterparty,impact_kind,kind,category FROM movements WHERE NOT reviewed"
        ):
            kind, category = _classify_values(
                event, amount, date, desc, ext, pmt, cpty, imp, compiled, cls_cache
            )
            if (kind, category) != (old_kind, old_cat):
                updates.append((kind, category, row_id))
        if updates:
            db.executemany("UPDATE movements SET kind=?, category=? WHERE id=?", updates)
    return len(updates)


def review_queue(db):
    return list(db.execute("""
        SELECT * FROM movements m WHERE kind IS NULL
        AND NOT (amount < 0 AND EXISTS(SELECT 1 FROM cards c WHERE c.id=m.source AND c.active))
        ORDER BY date,id
    """))


def classify_movement(db, movement, kind, category):
    if kind not in KINDS or not category.strip():
        raise ValueError("Choose a valid kind and a nonempty category.")
    with db:
        result = db.execute("UPDATE movements SET kind=?, category=?, reviewed=1 WHERE id=?",
                            (kind, category.strip(), movement))
        if not result.rowcount:
            raise ValueError("Unknown movement ID.")


def import_classifications(db, path=None, *, home=None):
    """Apply and remember manual classifications. A missing path reads ag.toml."""
    if path is None:
        if home is None or (path := configured_ag_path(home)) is None:
            raise ValueError("Expected a classifications file or ag.toml with a path.")
    return _apply_classifications(db, load_classification_file(path))


def apply_configured_ag(db, home):
    """Import AnalisisGastos when ag.toml names a file. None means it is not configured."""
    path = configured_ag_path(home)
    if path is None:
        return None
    return import_classifications(db, path)


def _apply_classifications(db, batch):
    if not isinstance(batch, ClassificationBatch):
        raise ValueError("Expected a classification batch.")
    if not batch.rows:
        return 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        cur = db.cursor()
        cur.row_factory = None
        if batch.strict_unknown:
            sources = [item.source for item in batch.rows]
            known = set()
            for start in range(0, len(sources), _IN_CHUNK):
                chunk = sources[start:start + _IN_CHUNK]
                placeholders = ",".join("?" * len(chunk))
                for (src,) in cur.execute(
                    f"SELECT DISTINCT source FROM movements WHERE source IN ({placeholders})", chunk
                ):
                    known.add(src)
            for item in batch.rows:
                if item.source not in known:
                    raise ValueError(f"Line {item.line}: unknown source ID.")

        groups = {}
        for item in batch.rows:
            mask = (item.spending_impact is not None, item.income_impact is not None)
            groups.setdefault(mask, []).append(item)

        count = 0
        for (has_spend, has_inc), items in groups.items():
            movement_cols = ["kind=?", "category=?", "reviewed=1"]
            stored_cols = ["kind=excluded.kind", "category=excluded.category"]
            if has_spend:
                movement_cols.append("spending_impact=?")
                stored_cols.append("spending_impact=excluded.spending_impact")
            if has_inc:
                movement_cols.append("income_impact=?")
                stored_cols.append("income_impact=excluded.income_impact")

            upd_params = []
            ins_params = []
            for item in items:
                p = [item.kind, item.category]
                if has_spend:
                    p.append(item.spending_impact)
                if has_inc:
                    p.append(item.income_impact)
                p.append(item.source)
                upd_params.append(p)
                ins_params.append((
                    item.source, item.kind, item.category,
                    item.spending_impact or "", item.income_impact or "",
                ))

            res = cur.executemany(f"UPDATE movements SET {', '.join(movement_cols)} WHERE source=?", upd_params)
            count += res.rowcount

            ic_chunk = min(1000, _SQLITE_MAX_VARS // 5)
            ic_suffix = f" ON CONFLICT(source) DO UPDATE SET {', '.join(stored_cols)}"
            for start in range(0, len(ins_params), ic_chunk):
                part = ins_params[start:start + ic_chunk]
                placeholders = ",".join(["(?,?,?,?,?)"] * len(part))
                cur.execute(
                    "INSERT INTO imported_classifications(source,kind,category,spending_impact,income_impact) "
                    f"VALUES {placeholders}{ic_suffix}",
                    [v for row in part for v in row],
                )
    return count


def reconcile(db, payment, reference, amount, code):
    with db:
        db.execute("BEGIN IMMEDIATE")
        _reconcile_line(db, payment, reference, amount, code)


def import_reconciliations(db, path):
    with path.open(encoding="utf-8-sig", newline="") as stream, db:
        reader = csv.DictReader(stream, strict=True)
        fields = reader.fieldnames or []
        if sorted(fields) not in (["line", "payment"], ["amount", "currency", "line", "payment"]):
            raise ValueError("Expected payment,line or payment,line,amount,currency headers.")
        db.execute("BEGIN IMMEDIATE")
        for row in reader:
            try:
                if None in row or any(v is None or not v.strip() for v in row.values()):
                    raise ValueError("Expected a value in every column.")
                _reconcile_line(db, row["payment"].strip(), row["line"], row.get("amount"), row.get("currency"))
            except ValueError as exc:
                raise ValueError(f"Line {reader.line_num}: {exc}") from exc


def _reconcile_line(db, payment, reference, amount, code):
    reference = reference.strip()
    card = db.execute("SELECT paid,currency,active FROM cards WHERE id=?", (payment,)).fetchone()
    if amount is None:
        if not card or card["paid"] is None:
            raise ValueError("Expected a payment with a known total.")
        value, code = card["paid"], card["currency"]
    else:
        value, code = cents(amount), currency(code)
    if not reference or value <= 0:
        raise ValueError("Use a unique statement line reference and a positive amount.")
    existing = db.execute("SELECT payment,amount,currency FROM statement_lines WHERE reference=?",
                          (reference,)).fetchone()
    if existing:
        if tuple(existing) != (payment, value, code):
            raise ValueError("That statement reference already identifies a different line.")
        return
    if not card or not card["active"] or card["paid"] is None or card["currency"] != code:
        raise ValueError("Expected an active payment with a known total in the same currency.")
    matched = db.execute("SELECT COALESCE(SUM(amount),0) FROM statement_lines WHERE payment=?",
                         (payment,)).fetchone()[0]
    if matched + value > card["paid"]:
        raise ValueError("Statement lines exceed the buyer's total.")
    db.execute("INSERT INTO statement_lines VALUES (?,?,?,?)", (reference, payment, value, code))
