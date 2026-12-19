"""Settlement rows, exact money and user-editable classification rules."""

import calendar
import csv
import hashlib
import io
import json
import re
import tomllib
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date as _date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

ARGENTINA = timezone(timedelta(hours=-3))
_MAX_CENTS = 2**63
_OP_CONTAINS, _OP_EXACT, _OP_PREFIX, _OP_WORD = 0, 1, 2, 3
KINDS = ("purchase", "transfer", "transfer_in", "transfer_out", "card_payment", "yield", "fee", "refund",
         "withdrawal", "loan", "other")
REQUIRED = {"SOURCE_ID", "TRANSACTION_DATE", "TRANSACTION_TYPE", "SETTLEMENT_NET_AMOUNT",
            "TRANSACTION_CURRENCY"}
DETAIL_FIELDS = ("description", "external_reference", "payment_method_type", "counterparty", "impact_kind")
FIELDS = {"transaction_type", *DETAIL_FIELDS}
OPERATORS = {"contains", "exact", "prefix", "word"}
DEFAULT_RULES = Path(__file__).with_name("rules.toml")
YIELD_MARKER = re.compile(
    r"\b(rendimientos?|yield|investment interest|money market|asset management gain)\b"
)


@dataclass(frozen=True)
class YieldHeuristic:
    start: time
    end: time
    max_cents: int
    category: str


@dataclass(frozen=True)
class _CompiledRules:
    by_direction: dict
    yield_heuristic: YieldHeuristic | None
    credit_fallback: str | None


@dataclass(frozen=True)
class ClassificationRules:
    rules: list
    yield_heuristic: YieldHeuristic | None = None
    credit_fallback: str | None = None
    _compiled_cache: _CompiledRules | None = field(default=None, init=False, repr=False, compare=False)


def cents(value):
    if type(value) is str:
        s = value.strip()
        if s:
            neg = False
            c0 = s[0]
            if c0 == "-":
                neg = True
                body = s[1:]
            elif c0 == "+":
                body = s[1:]
            else:
                body = s
            dot = body.find(".")
            if dot == -1:
                dot = body.find(",")
            if dot == -1:
                if body.isascii() and body.isdigit():
                    scaled = int(body) * 100
                    if scaled < _MAX_CENTS:
                        return -scaled if neg else scaled
            else:
                whole = body[:dot]
                frac = body[dot + 1:]
                if (whole and whole.isascii() and whole.isdigit()
                        and frac.isascii() and frac.isdigit() and len(frac) <= 2):
                    scaled = int(whole) * 100 + (int(frac) * 10 if len(frac) == 1 else int(frac))
                    if scaled < _MAX_CENTS:
                        return -scaled if neg else scaled
    try:
        amount = Decimal(str(value).strip().replace(",", "."))
        scaled = amount * 100
        if not scaled.is_finite() or scaled != scaled.to_integral_value() or abs(scaled) >= _MAX_CENTS:
            raise ValueError
        return int(scaled)
    except (InvalidOperation, ValueError):
        raise ValueError("Expected an amount in whole cents.") from None


def currency(value):
    if type(value) is str and len(value) == 3 and value.isascii() and value.isalpha() and value.isupper():
        return value
    if not isinstance(value, str) or not re.fullmatch("[A-Z]{3}", value):
        raise ValueError("Expected a three-letter currency code.")
    return value


_HOURS = frozenset(f"{h:02d}" for h in range(24))
_MINUTES = frozenset(f"{m:02d}" for m in range(60))
_UTC_TO_ART = {f"{h:02d}": f"{h - 3:02d}" for h in range(3, 24)}
_VALID_DAYS = {}


def _is_valid_day(day_text):
    ok = _VALID_DAYS.get(day_text)
    if ok is not None:
        return ok
    if (len(day_text) == 10 and day_text[4] == "-" and day_text[7] == "-"
            and day_text[:4].isascii() and day_text[:4].isdigit()
            and day_text[5:7].isascii() and day_text[5:7].isdigit()
            and day_text[8:10].isascii() and day_text[8:10].isdigit()):
        try:
            _date.fromisoformat(day_text)
            ok = True
        except ValueError:
            ok = False
    else:
        ok = False
    if len(_VALID_DAYS) < 4096:
        _VALID_DAYS[day_text] = ok
    return ok


def local_date(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Expected a timestamp with a UTC offset.")
    return stamp.astimezone(ARGENTINA)


def _local_date_iso(value):
    n = len(value)
    if n == 25 and value[19:] == "-03:00" and value[10] == "T" and value[13] == ":" and value[16] == ":":
        if (value[11:13] in _HOURS and value[14:16] in _MINUTES and value[17:19] in _MINUTES
                and _is_valid_day(value[:10])):
            return value
    elif n == 20 and value[19] == "Z" and value[10] == "T" and value[13] == ":" and value[16] == ":":
        art_h = _UTC_TO_ART.get(value[11:13])
        if (art_h is not None and value[14:16] in _MINUTES and value[17:19] in _MINUTES
                and _is_valid_day(value[:10])):
            return f"{value[:11]}{art_h}{value[13:19]}-03:00"
    return local_date(value).isoformat()


@lru_cache(maxsize=4096)
def _normalize_unicode(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold())
                   if not unicodedata.combining(c)).strip()


def normalize(value):
    if not value:
        return ""
    if value.isascii():
        return value.lower().strip()
    return _normalize_unicode(value)


def month_end(start):
    return start.replace(day=calendar.monthrange(start.year, start.month)[1],
                         hour=23, minute=59, second=59, microsecond=999000)


def _load_config(path):
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    if config.keys() - {"rule", "issuers", "yield_heuristic", "credit_fallback"}:
        raise ValueError("Unknown rules file section.")
    return config


def load_issuers(path):
    issuers = _load_config(path).get("issuers", {})
    if not isinstance(issuers, dict) or not all(
        isinstance(name, str) and name.strip() for name in issuers.values()
    ):
        raise ValueError("Expected issuer names in the [issuers] table.")
    # TOML parses bare numeric keys and quoted keys as strings.
    return {str(key): name for key, name in issuers.items()}


def _classification_section(config, name, fields, default_category, *, allow_empty_category=False):
    section = config.get(name, {})
    if not isinstance(section, dict) or section.keys() - (fields | {"enabled", "category"}):
        raise ValueError(f"Invalid [{name}] section.")
    enabled = section.get("enabled", name in config)
    category = section.get("category", default_category)
    if not isinstance(enabled, bool) or not isinstance(category, str):
        raise ValueError(f"Expected a boolean enabled and a string category in [{name}].")
    if not allow_empty_category and not category.strip():
        raise ValueError(f"Expected a boolean enabled and a nonempty category in [{name}].")
    return category.strip() if enabled else None


def _clock(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("Expected HH:MM in [yield_heuristic].")
    return time.fromisoformat(value)


def load_rules(path):
    config = _load_config(path)
    rules = config.get("rule", [])
    if not isinstance(rules, list):
        raise ValueError("Expected a list of [[rule]] sections.")
    for rule in rules:
        if (not isinstance(rule, dict) or rule.keys() - (OPERATORS | {"field", "kind", "category", "direction"})
                or rule.get("field") not in FIELDS or rule.get("kind") not in KINDS
                or rule.get("direction", "any") not in ("debit", "credit", "any")
                or len(OPERATORS & rule.keys()) != 1
                or not all(isinstance(rule.get(k), str) and normalize(rule[k])
                           for k in {"category"} | (OPERATORS & rule.keys()))):
            raise ValueError("Invalid classification rule.")
    category = _classification_section(config, "yield_heuristic", {"start", "end", "max_amount"}, "Rendimientos")
    heuristic = None
    if category is not None:
        section = config["yield_heuristic"]
        if "max_amount" not in section or (limit := cents(section["max_amount"])) <= 0:
            raise ValueError("Expected a positive max_amount in [yield_heuristic].")
        heuristic = YieldHeuristic(_clock(section.get("start", "00:00")), _clock(section.get("end", "02:59")),
                                   limit, category)
    fallback = _classification_section(config, "credit_fallback", set(), "", allow_empty_category=True)
    return ClassificationRules(rules, heuristic, fallback)


_FIELD_INDEX = {
    "transaction_type": 0,
    "description": 1,
    "external_reference": 2,
    "payment_method_type": 3,
    "counterparty": 4,
    "impact_kind": 5,
}


def _compile_rules(rules):
    if not isinstance(rules, ClassificationRules):
        rules = ClassificationRules(rules)
    cached = rules._compiled_cache
    if cached is not None:
        return cached
    by_dir = {"debit": [], "credit": [], "neutral": []}
    for rule in rules.rules:
        direction = rule.get("direction", "any")
        fidx = _FIELD_INDEX[rule["field"]]
        kind = rule["kind"]
        category = rule["category"]
        if "contains" in rule:
            entry = (fidx, _OP_CONTAINS, normalize(rule["contains"]), kind, category)
        elif "exact" in rule:
            entry = (fidx, _OP_EXACT, normalize(rule["exact"]), kind, category)
        elif "prefix" in rule:
            entry = (fidx, _OP_PREFIX, normalize(rule["prefix"]), kind, category)
        elif "word" in rule:
            pat = normalize(rule["word"])
            entry = (fidx, _OP_WORD, re.compile(r"\b" + re.escape(pat) + r"\b"), kind, category)
        else:
            continue
        if direction == "any":
            by_dir["debit"].append(entry)
            by_dir["credit"].append(entry)
            by_dir["neutral"].append(entry)
        elif direction in by_dir:
            by_dir[direction].append(entry)
    compiled = _CompiledRules(
        {k: tuple(v) for k, v in by_dir.items()},
        rules.yield_heuristic,
        rules.credit_fallback,
    )
    object.__setattr__(rules, "_compiled_cache", compiled)
    return compiled


def _classify_values(event, amount, date, desc, ext, pmt, cpty, imp, compiled, cache=None):
    if cache is not None:
        heuristic = compiled.yield_heuristic
        if amount > 0 and event == "SETTLEMENT" and heuristic is not None:
            ckey = (1, event, desc, ext, pmt, cpty, imp,
                    amount <= heuristic.max_cents, _in_yield_window(date, heuristic))
        else:
            ckey = (-1 if amount < 0 else (1 if amount > 0 else 0), event, desc, ext, pmt, cpty, imp)
        cached = cache.get(ckey)
        if cached is not None:
            return cached
        res = _classify_values_uncached(event, amount, date, desc, ext, pmt, cpty, imp, compiled)
        if len(cache) < 8192:
            cache[ckey] = res
        return res
    return _classify_values_uncached(event, amount, date, desc, ext, pmt, cpty, imp, compiled)


def _classify_values_uncached(event, amount, date, desc, ext, pmt, cpty, imp, compiled):
    if amount < 0:
        dir_rules = compiled.by_direction["debit"]
    elif amount > 0:
        dir_rules = compiled.by_direction["credit"]
    else:
        dir_rules = compiled.by_direction["neutral"]

    n0 = n1 = n2 = n3 = n4 = n5 = None
    for fidx, op, pat, kind, category in dir_rules:
        if fidx == 0:
            if not event and pat:
                continue
            if n0 is None:
                n0 = normalize(event)
            value = n0
        elif fidx == 1:
            raw1 = desc or cpty
            if not raw1 and pat:
                continue
            if n1 is None:
                n1 = normalize(raw1)
            value = n1
        elif fidx == 2:
            if not ext and pat:
                continue
            if n2 is None:
                n2 = normalize(ext)
            value = n2
        elif fidx == 3:
            if not pmt and pat:
                continue
            if n3 is None:
                n3 = normalize(pmt)
            value = n3
        elif fidx == 4:
            if not cpty and pat:
                continue
            if n4 is None:
                n4 = normalize(cpty)
            value = n4
        else:
            if not imp and pat:
                continue
            if n5 is None:
                n5 = normalize(imp)
            value = n5
        if op == _OP_CONTAINS:
            if pat in value:
                return kind, category
        elif op == _OP_EXACT:
            if pat == value:
                return kind, category
        elif op == _OP_PREFIX:
            if value.startswith(pat):
                return kind, category
        else:
            if value and pat.search(value):
                return kind, category

    if amount < 0 and ext:
        if n2 is None:
            n2 = normalize(ext)
        if n2.startswith(("ccpaymentprod_", "cctiprod-")):
            return "card_payment", "Tarjeta"

    if amount > 0 and event == "SETTLEMENT":
        n_desc = normalize(desc) if desc else ""
        if n_desc and YIELD_MARKER.search(n_desc.replace("_", " ").replace("-", " ")):
            return "yield", "Rendimientos"
        n_cpty = (n4 if n4 is not None else normalize(cpty)) if cpty else ""
        if n_cpty and YIELD_MARKER.search(n_cpty.replace("_", " ").replace("-", " ")):
            return "yield", "Rendimientos"
        n_ext = (n2 if n2 is not None else normalize(ext)) if ext else ""
        if n_ext and YIELD_MARKER.search(n_ext.replace("_", " ").replace("-", " ")):
            return "yield", "Rendimientos"
        n_imp = (n5 if n5 is not None else normalize(imp)) if imp else ""
        n_imp_clean = n_imp.replace("_", " ").replace("-", " ") if n_imp else ""
        if n_imp_clean and YIELD_MARKER.search(n_imp_clean):
            return "yield", "Rendimientos"
        if pmt:
            n_pmt = n3 if n3 is not None else normalize(pmt)
            if n_pmt and YIELD_MARKER.search(n_pmt.replace("_", " ").replace("-", " ")):
                return "yield", "Rendimientos"
        heuristic = compiled.yield_heuristic
        if heuristic is not None and amount <= heuristic.max_cents:
            if not n_desc and not n_cpty and not n_ext and not n_imp_clean:
                if _in_yield_window(date, heuristic):
                    return "yield", heuristic.category

    if amount > 0 and compiled.credit_fallback is not None:
        return "transfer_in", compiled.credit_fallback
    return None, None


def _in_yield_window(date_str, heuristic):
    if (len(date_str) >= 19 and date_str.endswith("-03:00")
            and date_str[10] == "T" and date_str[13] == ":"):
        clock = time(int(date_str[11:13]), int(date_str[14:16]))
    else:
        clock = local_date(date_str).time().replace(second=0, microsecond=0)
    if heuristic.start <= heuristic.end:
        return heuristic.start <= clock <= heuristic.end
    return clock >= heuristic.start or clock <= heuristic.end


def classify(row, rules):
    compiled = _compile_rules(rules)
    return _classify_values(
        row["event"], row["amount"], row["date"], row["description"],
        row["external_reference"], row["payment_method_type"],
        row["counterparty"], row["impact_kind"], compiled,
    )


def _blank_settlement_yield(row, heuristic):
    """Night credits with no text are rendimientos, unless impact_kind names another operation."""
    if heuristic is None or row["amount"] <= 0 or row["amount"] > heuristic.max_cents:
        return False
    if any(normalize(row[field]) for field in ("description", "counterparty", "external_reference")):
        return False
    impact = normalize(row["impact_kind"]).replace("_", " ").replace("-", " ")
    if impact and not YIELD_MARKER.search(impact):
        return False
    return _in_yield_window(row["date"], heuristic)


def _extract_metadata_impact(metadata):
    if not metadata:
        return ""
    if isinstance(metadata, str):
        if "impact_kind" not in metadata and "\\u" not in metadata:
            return ""
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return ""
    value = metadata.get("impact_kind") if isinstance(metadata, dict) else None
    return value.strip() if isinstance(value, str) else ""


def impact_kind(data):
    value = data.get("impact_kind")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return _extract_metadata_impact(data.get("metadata"))


def _identity_digest(source, event, date, currency_code, amount):
    if type(amount) is int and type(source) is str and type(event) is str and type(date) is str and type(currency_code) is str:
        joined = source + event + date + currency_code
        if joined.isascii() and joined.isprintable() and '"' not in joined and "\\" not in joined:
            return hashlib.sha256(
                f'["{source}", "{event}", "{date}", "{currency_code}", {amount}]'.encode()
            ).hexdigest()
    return hashlib.sha256(json.dumps([source, event, date, currency_code, amount]).encode()).hexdigest()


def movement_identity(row, occurrences):
    # Financial fields match the same movement across reports with different metadata.
    digest = _identity_digest(row["source"], row["event"], row["date"], row["currency"], row["amount"])
    occurrences[digest] += 1
    return f"{digest}.{occurrences[digest]}"


def _repair_quotes(text):
    # Some MP exports embed unescaped JSON quotes inside an already quoted field.
    # Escape interior quotes only, preserving standard doubled quotes and newlines.
    if '"' not in text:
        return text
    n = len(text)
    out = None
    last = 0
    pos = 0
    quoted = False
    find = text.find
    while True:
        q = find('"', pos)
        if q == -1:
            break
        if quoted:
            nxt = q + 1
            if nxt < n and text[nxt] == '"':
                pos = nxt + 1
            elif nxt == n or text[nxt] in ";\r\n":
                quoted = False
                pos = nxt
            else:
                if out is None:
                    out = []
                out.append(text[last:nxt])
                out.append('"')
                last = nxt
                pos = nxt
        else:
            if q == 0 or text[q - 1] in ";\r\n":
                quoted = True
            pos = q + 1
    if out is None:
        return text
    out.append(text[last:])
    return "".join(out)


def _parse_report_records(payload):
    """Yield compact mutable lists: [identity, source, date, event, amount, currency,
    description, external_reference, payment_method_type, counterparty, impact_kind, report_origin]."""
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = payload.decode("cp1252")
    text = _repair_quotes(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=";", strict=True)
    headers = [h.strip().upper() for h in next(reader, [])]
    n_headers = len(headers)
    if not REQUIRED.issubset(headers) or n_headers != len(set(headers)):
        raise ValueError("Invalid settlement headers. Check the report columns and ';' separator.")
    col = {name: i for i, name in enumerate(headers)}
    i_source = col["SOURCE_ID"]
    i_date = col["TRANSACTION_DATE"]
    i_event = col["TRANSACTION_TYPE"]
    i_amount = col["SETTLEMENT_NET_AMOUNT"]
    i_curr = col["TRANSACTION_CURRENCY"]
    i_desc = col.get("DESCRIPTION")
    i_ext = col.get("EXTERNAL_REFERENCE")
    i_pmt = col.get("PAYMENT_METHOD_TYPE")
    i_cpty = col.get("COUNTERPARTY")
    i_imp = col.get("IMPACT_KIND")
    i_meta = col.get("METADATA")

    occurrences = {}
    valid_curr = {"ARS": "ARS", "USD": "USD"}
    valid_event = {}
    cents_cache = {}
    meta_cache = {}
    _iso = _local_date_iso
    _curr = currency
    _cents = cents
    _sha256 = hashlib.sha256
    _digest = _identity_digest
    _meta = _extract_metadata_impact
    _get_curr = valid_curr.get
    _get_event = valid_event.get
    _get_cents = cents_cache.get
    _get_meta = meta_cache.get
    _get_occ = occurrences.get
    for values in reader:
        if not values:
            continue
        if len(values) != n_headers:
            raise ValueError(f"Wrong number of columns near line {reader.line_num}.")
        raw_src = values[i_source]
        source = raw_src.strip() if raw_src else ""
        raw_date = values[i_date]
        date = _iso(raw_date.strip() if raw_date else "")

        raw_curr = values[i_curr]
        code = _get_curr(raw_curr)
        if code is None:
            code = _curr(raw_curr.strip().upper())
            if len(valid_curr) < 64:
                valid_curr[raw_curr] = code

        raw_amt = values[i_amount]
        amount = _get_cents(raw_amt)
        if amount is None:
            amount = _cents(raw_amt)
            if len(cents_cache) < 4096:
                cents_cache[raw_amt] = amount

        raw_event = values[i_event]
        ev_info = _get_event(raw_event)
        if ev_info is None:
            event = raw_event.strip().upper()
            if not event:
                raise ValueError("Missing settlement event type.")
            ev_safe = event.isascii() and event.isprintable() and '"' not in event and "\\" not in event
            ev_info = (event, ev_safe)
            if len(valid_event) < 64:
                valid_event[raw_event] = ev_info
        event, ev_safe = ev_info

        if i_desc is not None:
            s = values[i_desc]
            desc = s.strip() if s else ""
        else:
            desc = ""
        if i_ext is not None:
            s = values[i_ext]
            ext = s.strip() if s else ""
        else:
            ext = ""
        if i_pmt is not None:
            s = values[i_pmt]
            pmt = s.strip() if s else ""
        else:
            pmt = ""
        if i_cpty is not None:
            s = values[i_cpty]
            cpty = s.strip() if s else ""
        else:
            cpty = ""
        if i_imp is not None:
            s = values[i_imp]
            imp = s.strip() if s else ""
        else:
            imp = ""
        if not imp and i_meta is not None:
            raw_meta = values[i_meta]
            if raw_meta:
                cached_imp = _get_meta(raw_meta)
                if cached_imp is None:
                    cached_imp = _meta(raw_meta.strip())
                    if len(meta_cache) < 1024:
                        meta_cache[raw_meta] = cached_imp
                imp = cached_imp

        if ev_safe and (not source or (source.isascii() and source.isdigit())):
            digest = _sha256(f'["{source}", "{event}", "{date}", "{code}", {amount}]'.encode()).hexdigest()
        else:
            digest = _digest(source, event, date, code, amount)
        count = _get_occ(digest, 0) + 1
        occurrences[digest] = count
        identity = f"{digest}.{count}"
        yield [identity, source, date, event, amount, code, desc, ext, pmt, cpty, imp, 0]


def parse_report(payload):
    for rec in _parse_report_records(payload):
        yield {
            "source": rec[1],
            "date": rec[2],
            "event": rec[3],
            "amount": rec[4],
            "currency": rec[5],
            "description": rec[6],
            "external_reference": rec[7],
            "payment_method_type": rec[8],
            "counterparty": rec[9],
            "impact_kind": rec[10],
            "identity": rec[0],
        }
