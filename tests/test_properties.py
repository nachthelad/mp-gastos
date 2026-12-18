"""Hypothesis properties for bugs fixed in mp-gastos.

Each test names the fixing commit in its docstring and starts from the smallest
input that triggered the bug. Profiles are fixed-seed and small enough for CI.
Nothing here reads ``.env`` or opens a network connection.
"""

import json
import os
import unittest
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import HealthCheck, assume, example, given, settings, strategies as st

from mp_gastos.ag import load_classification_file
from mp_gastos.client import MercadoPagoClient, MercadoPagoError, ready_files, report_task_id
from mp_gastos.ledger import (classify_movement, database, import_classifications, import_reconciliations,
                             import_report, import_reports, initialize, reclassify)
from mp_gastos.report import monthly_data
from mp_gastos.settlements import (ARGENTINA, ClassificationRules, YieldHeuristic, cents, classify, impact_kind,
                                  load_issuers, load_rules, local_date, movement_identity, parse_report)
from mp_gastos.sync import _same_end, sync_cards

_PROFILE = dict(derandomize=True, deadline=None, database=None,
                suppress_health_check=[HealthCheck.too_slow])
PURE = settings(max_examples=40, **_PROFILE)
DB = settings(max_examples=12, **_PROFILE)

UTC = timezone.utc
HEURISTIC = YieldHeuristic(time(0, 0), time(2, 59), 100_000, "Rendimientos")
OVERNIGHT = YieldHeuristic(time(23, 59), time(0, 1), 100_000, "Interés de prueba")
COLUMNS = ("SOURCE_ID", "TRANSACTION_DATE", "TRANSACTION_TYPE", "SETTLEMENT_NET_AMOUNT",
           "TRANSACTION_CURRENCY", "DESCRIPTION", "COUNTERPARTY", "EXTERNAL_REFERENCE",
           "PAYMENT_METHOD_TYPE", "IMPACT_KIND", "METADATA")
def money_text(value):
    sign = "-" if value < 0 else ""
    whole, frac = divmod(abs(value), 100)
    return f"{sign}{whole}.{frac:02d}"


def csv_field(value):
    text = str(value)
    if any(char in text for char in '";\r\n'):
        return '"' + text.replace('"', '""') + '"'
    return text


def settlement_csv(rows):
    lines = [";".join(COLUMNS)]
    for row in rows:
        lines.append(";".join(csv_field(row.get(column, "")) for column in COLUMNS))
    return ("\n".join(lines) + "\n").encode()


def csv_row(**overrides):
    row = {
        "SOURCE_ID": "72001",
        "TRANSACTION_DATE": "2026-04-18T08:00:00-03:00",
        "TRANSACTION_TYPE": "SETTLEMENT",
        "SETTLEMENT_NET_AMOUNT": "1.11",
        "TRANSACTION_CURRENCY": "ARS",
        "DESCRIPTION": "",
        "COUNTERPARTY": "",
        "EXTERNAL_REFERENCE": "",
        "PAYMENT_METHOD_TYPE": "",
        "IMPACT_KIND": "",
        "METADATA": "",
    }
    row.update(overrides)
    return row


def movement(**overrides):
    row = {
        "source": "72001",
        "event": "SETTLEMENT",
        "date": "2026-04-02T01:15:30-03:00",
        "currency": "ARS",
        "amount": 100,
        "description": "",
        "external_reference": "",
        "payment_method_type": "",
        "counterparty": "",
        "impact_kind": "",
    }
    row.update(overrides)
    return row


def art_stamp(hour, minute, second=0, day=2):
    return datetime(2026, 4, day, hour, minute, second, tzinfo=ARGENTINA).isoformat()


def snapshot(db):
    return [tuple(row) for row in db.execute("""
        SELECT identity, source, date, event, amount, currency, description, counterparty,
               external_reference, payment_method_type, impact_kind, report_origin, kind, category,
               reviewed, spending_impact, income_impact
        FROM movements ORDER BY identity
    """)]


def same_second(left, right):
    """Independent spec for the report-window comparison fixed in 4fa82d8."""
    left, right = local_date(left), local_date(right)
    if left.microsecond and right.microsecond:
        return left == right
    return left.replace(microsecond=0) == right.replace(microsecond=0)


@st.composite
def api_timestamps(draw):
    naive = draw(st.datetimes(datetime(2024, 1, 1), datetime(2027, 6, 1)))
    micro = 0 if draw(st.booleans()) else draw(st.integers(1, 999)) * 1000
    stamp = naive.replace(microsecond=micro, tzinfo=draw(st.sampled_from([UTC, ARGENTINA])))
    return stamp.isoformat().replace("+00:00", "Z")


@st.composite
def settlement_batch(draw):
    rows = []
    for _ in range(draw(st.integers(1, 4))):
        day = draw(st.integers(1, 28))
        hour = draw(st.integers(0, 23))
        minute = draw(st.integers(0, 59))
        rows.append(csv_row(
            SOURCE_ID=draw(st.from_regex(r"[1-9][0-9]{0,5}", fullmatch=True)),
            TRANSACTION_DATE=f"2026-04-{day:02d}T{hour:02d}:{minute:02d}:00-03:00",
            TRANSACTION_TYPE=draw(st.sampled_from(["SETTLEMENT", "PAYOUT", "REFUND", "TRANSFER", "YIELD"])),
            SETTLEMENT_NET_AMOUNT=money_text(draw(st.integers(-50_000, 50_000))),
            TRANSACTION_CURRENCY=draw(st.sampled_from(["ARS", "USD"])),
            DESCRIPTION=draw(st.text(alphabet="abc ", min_size=0, max_size=12)),
            COUNTERPARTY=draw(st.text(alphabet="xyz ", min_size=0, max_size=8)),
        ))
    return rows


class MoneyAndIdentityTests(unittest.TestCase):
    """cents() has been exact since c813cd4. 4fa82d8 and c1507a8 fixed identity and sync windows."""

    @settings(PURE)
    @example(0)
    @example(1)
    @example(-1)
    @example(29)
    @example(115)
    @example(2**53 + 3)
    @given(st.integers(-(2**62), 2**62))
    def test_cents_round_trips_every_centavo(self, value):
        """A centavo amount formatted with '.' or ',' comes back unchanged. No rounding."""
        text = money_text(value)
        self.assertEqual(cents(text), value)
        self.assertEqual(cents(f"  {text.replace('.', ',')}  "), value)

    @settings(PURE)
    @given(st.integers(-100_000, 100_000), st.integers(0, 99), st.integers(1, 9))
    def test_cents_rejects_subcentavo_amounts(self, whole, frac, extra):
        """1.234 and 1,234 are not whole centavos. Truncating them would lose a fraction."""
        sign = "-" if whole < 0 else ""
        text = f"{sign}{abs(whole)}.{frac:02d}{extra}"
        for candidate in (text, text.replace(".", ",")):
            with self.assertRaises(ValueError, msg=candidate):
                cents(candidate)

    def test_cents_rejects_non_amounts_and_overflow(self):
        for text in ("", "NaN", "Infinity", "-Infinity", "1.2.3", money_text(2**63), money_text(-(2**63))):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    cents(text)

    @settings(PURE)
    @example("2026-05-01T02:59:59.999Z", "2026-05-01T02:59:59Z")
    @example("2026-05-01T02:59:59.999Z", "2026-04-30T23:59:59-03:00")
    @example("2026-05-01T02:59:59.999Z", "2026-05-01T02:59:58Z")
    @example("2026-05-01T02:59:59.999Z", "2026-05-01T02:59:59.001Z")
    @given(api_timestamps(), api_timestamps())
    def test_same_end_treats_a_missing_fraction_as_the_same_second(self, left, right):
        """4fa82d8. Smallest input: list end 2026-05-01T02:59:59Z vs saved ...59.999Z."""
        self.assertEqual(_same_end(left, right), same_second(left, right))

    @settings(PURE)
    @example("301", None, None)
    @example("301", "901", None)
    @example(None, "301", None)
    @example(None, None, "901")
    @example(None, None, None)
    @given(st.one_of(st.none(), st.from_regex(r"[1-9][0-9]{0,6}", fullmatch=True)),
           st.one_of(st.none(), st.from_regex(r"[1-9][0-9]{0,6}", fullmatch=True)),
           st.one_of(st.none(), st.from_regex(r"[1-9][0-9]{0,6}", fullmatch=True)))
    def test_report_task_id_prefers_task_then_list_id(self, task, ident, report):
        """4fa82d8. Smallest input: {"id": 301, "report_id": null} with no task_id."""
        payload = {}
        if task is not None:
            payload["task_id"] = task
        if ident is not None:
            payload["id"] = ident
        if report is not None:
            payload["report_id"] = report
        self.assertEqual(report_task_id(payload), str(task or ident or report or ""))

    @settings(PURE)
    @example("available", ["fictional.csv"])
    @example("processed", ["fictional.csv"])
    @example("pending", ["fictional.csv"])
    @example("available", ["notes.txt", "other.CSV"])
    @given(st.sampled_from(["processed", "available", "pending", "failed", "PROCESSING"]),
           st.lists(st.from_regex(r"[a-z]{1,8}\.(csv|CSV|txt)", fullmatch=True), max_size=4))
    def test_ready_files_accepts_available_status_and_nested_csvs(self, status, names):
        """4fa82d8. Smallest input: status available and files[].name fictional.csv, no file_name."""
        report = {"status": status, "files": [{"name": name} for name in names]}
        expected = [name for name in names if name.lower().endswith(".csv")]
        if status.lower() not in ("processed", "available"):
            expected = []
        self.assertEqual(ready_files(report), expected)
        named = {"status": "available", "file_name": "a.csv", "files": [{"name": "b.csv"}]}
        self.assertEqual(ready_files(named), ["a.csv"])

    @settings(PURE)
    @example(2, "", 27, 84)
    @given(st.integers(1, 6), st.text(alphabet="ab ", max_size=8), st.integers(-4000, 4000), st.integers(1, 2000))
    def test_identity_ignores_metadata_and_keeps_copies_and_amounts_distinct(self, copies, note, amount, gap):
        """c1507a8. Financial identity ignores description. Copies and different amounts stay distinct."""
        row = movement(description=note, amount=amount)
        occurrences = Counter()
        identities = [movement_identity(row, occurrences) for _ in range(copies)]
        self.assertEqual(len(set(identities)), copies)
        self.assertTrue(all(item.rsplit(".", 1)[0] == identities[0].rsplit(".", 1)[0] for item in identities))
        renamed = movement_identity(movement(**{**row, "counterparty": "otra", "description": note + "x"}), Counter())
        self.assertEqual(renamed, identities[0])
        other = movement_identity(movement(**{**row, "amount": amount + gap}), Counter())
        self.assertNotEqual(other.rsplit(".", 1)[0], identities[0].rsplit(".", 1)[0])

    @settings(PURE)
    @example("de")
    @given(st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=12))
    def test_unescaped_quotes_inside_a_field_do_not_shift_columns(self, word):
        """c813cd4. Smallest input: DESCRIPTION containing Nube "de" papel without doubled quotes."""
        header = ";".join(COLUMNS)
        raw = f'{header}\n1;2026-04-02T10:00:00-03:00;SETTLEMENT;-1.50;ARS;"Nube "{word}" papel";;;;;\n'
        doubled = f'{header}\n1;2026-04-02T10:00:00-03:00;SETTLEMENT;-1.50;ARS;"Nube ""{word}"" papel";;;;;\n'
        for payload in (raw.encode(), doubled.encode()):
            rows = list(parse_report(payload))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["description"], f'Nube "{word}" papel')
            self.assertEqual(rows[0]["amount"], -150)
            self.assertEqual(rows[0]["source"], "1")


class ClassificationTests(unittest.TestCase):
    """Rules, yield heuristic, word boundaries and the credit fallback. c1507a8, 3ef3c21, 7bdeb9f, efb6222."""

    @settings(PURE)
    @example("Factura de ", "")
    @example("", "")
    @example("", ".")
    @given(st.sampled_from(["", "Factura de ", "pago "]), st.sampled_from(["", " natural", "."]))
    def test_word_rules_match_a_whole_word_only(self, prefix, suffix):
        """3ef3c21. Smallest input: word "gas" matches "Factura de gas" and not "Gasolinera"."""
        rules = ClassificationRules([{
            "field": "description", "word": "gas", "kind": "purchase", "category": "Servicios", "direction": "debit",
        }])
        matched = movement(description=f"{prefix}gas{suffix}", amount=-100)
        self.assertEqual(classify(matched, rules), ("purchase", "Servicios"))
        for text in ("GAS", "Gás", "el gas"):
            self.assertEqual(classify(movement(description=text, amount=-100), rules)[0], "purchase")
        for blocked in ("Gasolinera", "gaseosa", "gasoil", "xgas"):
            self.assertIsNone(classify(movement(description=blocked, amount=-100), rules)[0])

    @settings(PURE)
    @example("purchase", "loan")
    @given(st.sampled_from(["purchase", "loan", "fee", "other"]), st.sampled_from(["refund", "transfer_in", "yield"]))
    def test_the_first_matching_rule_wins(self, first, second):
        """3ef3c21. Ordered [[rule]] sections: the first match stops the search."""
        rules = ClassificationRules([
            {"field": "description", "contains": "nube", "kind": first, "category": "Primera", "direction": "any"},
            {"field": "description", "contains": "nube", "kind": second, "category": "Segunda", "direction": "any"},
        ])
        self.assertEqual(classify(movement(description="Nube de papel", amount=-50), rules), (first, "Primera"))

    @settings(PURE)
    @example("")
    @given(st.just(""))
    def test_blank_description_falls_back_to_counterparty(self, description):
        """c1507a8. Smallest input: empty DESCRIPTION and COUNTERPARTY Financiera Ámbar."""
        rules = ClassificationRules([{
            "field": "description", "contains": "ambar", "kind": "loan", "category": "Cuotas", "direction": "debit",
        }])
        blank = movement(description=description, counterparty="Financiera Ámbar", amount=-2000)
        self.assertEqual(classify(blank, rules), ("loan", "Cuotas"))
        filled = movement(description="Otra cosa", counterparty="Financiera Ámbar", amount=-2000)
        self.assertIsNone(classify(filled, rules)[0])

    @settings(PURE)
    @example("ccpaymentprod_", "demo")
    @example("cctiprod-", "demo")
    @given(st.sampled_from(["ccpaymentprod_", "cctiprod-"]), st.from_regex(r"[a-z0-9]{0,8}", fullmatch=True))
    def test_card_payment_references_classify_only_debits(self, prefix, tail):
        """c1507a8. Smallest input: EXTERNAL_REFERENCE CcTiPrOd-demo on a debit, with no rules."""
        rules = ClassificationRules([], None, "Transferencias recibidas")
        debit = movement(amount=-4100, external_reference=prefix.upper() + tail)
        credit = movement(amount=4100, external_reference=prefix.upper() + tail)
        self.assertEqual(classify(debit, rules)[0], "card_payment")
        self.assertNotEqual(classify(credit, rules)[0], "card_payment")
        self.assertIsNone(classify(movement(amount=-4100, external_reference="other-" + tail), rules)[0])

    @settings(PURE)
    @example(0, 30, 0, 1200)
    @example(2, 59, 59, 100_000)
    @example(3, 0, 0, 1200)
    @example(1, 0, 0, 100_001)
    @given(st.integers(0, 23), st.integers(0, 59), st.integers(0, 59), st.integers(1, 200_000))
    def test_yield_heuristic_respects_window_cap_and_rule_order(self, hour, minute, second, amount):
        """3ef3c21. Blank SETTLEMENT credits inside 00:00–02:59 and under the cap are yields."""
        rules = ClassificationRules([], HEURISTIC, "Transferencias recibidas")
        row = movement(amount=amount, date=art_stamp(hour, minute, second), impact_kind="")
        kind = classify(row, rules)[0]
        inside = hour < 2 or (hour == 2 and minute <= 59)
        if amount <= 100_000 and inside:
            self.assertEqual(kind, "yield")
        else:
            self.assertEqual(kind, "transfer_in")
        overridden = ClassificationRules([{
            "field": "transaction_type", "contains": "SETTLEMENT", "kind": "loan",
            "category": "Cuotas", "direction": "credit",
        }], HEURISTIC, "Transferencias recibidas")
        night = movement(amount=100, date=art_stamp(0, 30))
        self.assertEqual(classify(night, overridden), ("loan", "Cuotas"))
        wrapped = movement(amount=100, date=art_stamp(23, 59), event="SETTLEMENT")
        noon = movement(amount=100, date=art_stamp(12, 0))
        overnight_rules = ClassificationRules([], OVERNIGHT, "")
        self.assertEqual(classify(wrapped, overnight_rules)[0], "yield")
        self.assertEqual(classify(noon, overnight_rules)[0], "transfer_in")

    @settings(PURE)
    @example("loan_disbursement")
    @example("outgoing_payment")
    @given(st.sampled_from(["loan_disbursement", "outgoing_payment", "payout", "account_money"]))
    def test_a_different_impact_kind_is_not_a_yield(self, impact):
        """efb6222. Smallest input: SETTLEMENT 10.00 at 00:30 with IMPACT_KIND loan_disbursement."""
        rules = ClassificationRules([], HEURISTIC, "Transferencias recibidas")
        row = movement(amount=1000, date=art_stamp(0, 30), impact_kind=impact)
        self.assertEqual(classify(row, rules), ("transfer_in", "Transferencias recibidas"))
        self.assertNotEqual(classify(row, rules)[0], "yield")

    @settings(PURE)
    @example("asset_management_gain")
    @example("rendimiento")
    @example("investment interest")
    @given(st.sampled_from([
        "rendimiento", "rendimientos", "yield", "investment interest", "money market",
        "asset management gain", "asset_management_gain",
    ]))
    def test_explicit_yield_markers_classify_outside_the_window(self, marker):
        """c1507a8. A large afternoon SETTLEMENT credit with an explicit yield marker is still a yield."""
        rules = ClassificationRules([], HEURISTIC, "Transferencias recibidas")
        row = movement(amount=500_000, date=art_stamp(15, 0), impact_kind=marker)
        self.assertEqual(classify(row, rules), ("yield", "Rendimientos"))

    def test_empty_credit_fallback_still_classifies(self):
        """7bdeb9f. Smallest input: [credit_fallback] enabled with category = ""."""
        afternoon = movement(amount=2000, date=art_stamp(15, 0))
        for enabled, literal in (
            (True, 'category = ""'), (True, "category = ''"), (True, 'category = "  "'), (True, ""),
            (False, 'category = ""'), (False, ""),
        ):
            with self.subTest(enabled=enabled, literal=literal):
                with TemporaryDirectory() as tmp:
                    path = Path(tmp) / "rules.toml"
                    path.write_text(f"[credit_fallback]\nenabled = {str(enabled).lower()}\n{literal}\n",
                                    encoding="utf-8")
                    rules = load_rules(path)
                    kind, category = classify(afternoon, rules)
                if enabled:
                    self.assertEqual((kind, category), ("transfer_in", ""))
                else:
                    self.assertEqual((kind, category), (None, None))

    def test_account_money_without_a_rule_stays_unclassified(self):
        """efb6222. Smallest input: debit SETTLEMENT "Pago con dinero en cuenta" / account_money."""
        rules = ClassificationRules([], HEURISTIC, "Transferencias recibidas")
        row = movement(amount=-3_543_478, date=art_stamp(15, 0), description="Pago con dinero en cuenta",
                       payment_method_type="account_money")
        self.assertEqual(classify(row, rules), (None, None))

    @settings(PURE)
    @example("loan_disbursement")
    @given(st.from_regex(r"[a-z][a-z_]{0,16}", fullmatch=True))
    def test_metadata_supplies_impact_kind_when_the_column_is_blank(self, token):
        """3ef3c21. IMPACT_KIND wins; otherwise METADATA JSON supplies impact_kind."""
        self.assertEqual(impact_kind({"impact_kind": "  explicit  ", "metadata": {"impact_kind": token}}), "explicit")
        self.assertEqual(impact_kind({"metadata": json.dumps({"impact_kind": f"  {token}  "})}), token)
        self.assertEqual(impact_kind({"metadata": "{"}), "")
        payload = settlement_csv([csv_row(IMPACT_KIND="", METADATA=json.dumps({"impact_kind": token}))])
        self.assertEqual(list(parse_report(payload))[0]["impact_kind"], token)
        explicit = settlement_csv([csv_row(IMPACT_KIND="column_value",
                                           METADATA=json.dumps({"impact_kind": token}))])
        self.assertEqual(list(parse_report(explicit))[0]["impact_kind"], "column_value")


class SyncClientTests(unittest.TestCase):
    @settings(PURE)
    @example("100")
    @given(st.from_regex(r"[1-9][0-9]{0,8}", fullmatch=True))
    def test_payment_enricher_caches_calls_and_reads_impact_kind(self, source):
        """c1507a8 cache, 3ef3c21 impact_kind. 400/403/404 become empty; other errors propagate."""
        calls = []

        def get_payment(payment_id):
            calls.append(payment_id)
            if payment_id == "404":
                raise MercadoPagoError("missing", status=404)
            if payment_id == "500":
                raise MercadoPagoError("down", status=500)
            return {"metadata": {"impact_kind": "loan_disbursement"}, "payer": {"id": "9", "first_name": "Luna"},
                    "collector": {"id": "430"}}

        with patch.dict(os.environ, {"MP_ACCESS_TOKEN": "fixture-only"}):
            client = MercadoPagoClient(env_file=Path("/tmp/mp-gastos-no-env"))
        client.get_payment = get_payment
        enrich = client.payment_enricher("430")
        assume(source not in {"404", "500"})
        first = enrich(source)
        second = enrich(source)
        self.assertEqual(first["impact_kind"], "loan_disbursement")
        self.assertEqual(second, first)
        self.assertEqual(calls, [source])
        self.assertEqual(enrich("abc"), {})
        self.assertEqual(enrich("404"), {})
        with self.assertRaises(MercadoPagoError):
            enrich("500")
        self.assertNotIn("abc", calls)


class LedgerPropertyTests(unittest.TestCase):
    """Each example opens its own ledger. unittest setUp runs once per method, not once per example."""

    def use_ledger(self):
        closer = getattr(self, "_close_ledger", None)
        if closer is not None:
            closer()
        temporary = TemporaryDirectory()
        home = Path(temporary.name)
        initialize(home)
        context = database(home)
        db = context.__enter__()

        def close():
            context.__exit__(None, None, None)
            temporary.cleanup()

        self._close_ledger = close
        self.home = home
        self.db = db
        self.rules = load_rules(home / "rules.toml")

    def tearDown(self):
        closer = getattr(self, "_close_ledger", None)
        if closer is not None:
            closer()
            self._close_ledger = None

    @settings(DB)
    @given(settlement_batch())
    def test_importing_reports_twice_leaves_the_ledger_unchanged(self, rows):
        """4fa82d8 / c1507a8. Reimporting the same CSV updates in place and does not double the ledger."""
        self.use_ledger()
        payload = settlement_csv(rows)
        import_report(self.db, payload, self.rules)
        first = snapshot(self.db)
        import_report(self.db, payload, self.rules)
        self.assertEqual(snapshot(self.db), first)
        self.assertGreaterEqual(len(first), 1)

    @settings(DB)
    @example(2)
    @example(4)
    @given(st.integers(2, 6))
    def test_identical_rows_in_one_report_get_distinct_identities(self, copies):
        """c1507a8. Smallest input: the same SOURCE_ID, timestamp and amount repeated in one CSV."""
        self.use_ledger()
        payload = settlement_csv([csv_row()] * copies)
        import_report(self.db, payload, self.rules)
        self.assertEqual(self.db.execute("SELECT count(*) FROM movements").fetchone()[0], copies)
        import_report(self.db, payload, self.rules)
        self.assertEqual(self.db.execute("SELECT count(*) FROM movements").fetchone()[0], copies)

    @settings(DB)
    @example(111, 27)
    @given(st.integers(-8000, 8000), st.integers(-8000, 8000))
    def test_daily_and_monthly_keep_both_amounts_for_one_source(self, left, right):
        """c1507a8. Smallest input: source 72001 SETTLEMENT 1.11 and 0.27 on 2026-04-18T08:00:00-03:00."""
        self.use_ledger()
        assume(left != right)
        daily = settlement_csv([csv_row(SETTLEMENT_NET_AMOUNT=money_text(left), IMPACT_KIND="asset_management_gain")])
        monthly = settlement_csv([csv_row(SETTLEMENT_NET_AMOUNT=money_text(right), DESCRIPTION="otra")])
        import_reports(self.db, [monthly], self.rules, daily=[daily])
        amounts = sorted(row[0] for row in self.db.execute("SELECT amount FROM movements WHERE source='72001'"))
        self.assertEqual(amounts, sorted((left, right)))

    @settings(DB)
    @example("Librería", "daily")
    @given(st.from_regex(r"[A-Za-z][A-Za-z ]{0,16}", fullmatch=True), st.sampled_from(["daily", "monthly"]))
    def test_blank_fields_do_not_erase_the_other_report(self, text, filled):
        """c1507a8. An empty description in one file must not wipe the text from the other."""
        self.use_ledger()
        rich = csv_row(DESCRIPTION=text, COUNTERPARTY="Nube")
        poor = csv_row(DESCRIPTION="", COUNTERPARTY="")
        if filled == "daily":
            import_reports(self.db, [settlement_csv([poor])], self.rules, daily=[settlement_csv([rich])])
        else:
            import_reports(self.db, [settlement_csv([rich])], self.rules, daily=[settlement_csv([poor])])
        stored = self.db.execute("SELECT description, counterparty FROM movements").fetchone()
        self.assertEqual(tuple(stored), (text, "Nube"))

    def test_report_origin_keeps_every_source_that_contained_the_row(self):
        """c1507a8. A row seen in the daily and the monthly keeps both origin flags after a later monthly import."""
        self.use_ledger()
        payload = settlement_csv([csv_row()])
        import_reports(self.db, [payload], self.rules, daily=[payload])
        self.assertEqual(self.db.execute("SELECT report_origin FROM movements").fetchone()[0], 3)
        import_reports(self.db, [payload], self.rules)
        self.assertEqual(self.db.execute("SELECT report_origin FROM movements").fetchone()[0], 3)

    @settings(DB)
    @example("Manual", "purchase")
    @given(st.from_regex(r"[A-Za-z][A-Za-z]{0,12}", fullmatch=True),
           st.sampled_from(["purchase", "other", "loan", "transfer_out"]))
    def test_manual_classifications_survive_reclassify_and_reimport(self, category, kind):
        """c1507a8 review flag, 7bdeb9f priority. A reviewed row is not rewritten by rules or sync."""
        self.use_ledger()
        payload = settlement_csv([csv_row(DESCRIPTION="Nube de papel", SETTLEMENT_NET_AMOUNT="-10.00")])
        import_report(self.db, payload, ClassificationRules([]))
        movement_id = self.db.execute("SELECT id FROM movements").fetchone()[0]
        classify_movement(self.db, movement_id, kind, category)
        rules = ClassificationRules([{
            "field": "description", "contains": "nube", "kind": "fee", "category": "Otra", "direction": "debit",
        }])
        self.assertEqual(reclassify(self.db, rules), 0)
        import_report(self.db, payload, rules)
        stored = self.db.execute("SELECT kind, category, reviewed FROM movements").fetchone()
        self.assertEqual(tuple(stored), (kind, category, 1))

    def test_unreviewed_movements_follow_the_latest_rules(self):
        """c1507a8. reclassify updates rows that were not reviewed and leaves them alone the second time."""
        self.use_ledger()
        payload = settlement_csv([csv_row(DESCRIPTION="Nube de papel", SETTLEMENT_NET_AMOUNT="-10.00")])
        import_report(self.db, payload, ClassificationRules([]))
        rules = ClassificationRules([{
            "field": "description", "contains": "nube", "kind": "purchase", "category": "Libros", "direction": "debit",
        }])
        self.assertEqual(reclassify(self.db, rules), 1)
        self.assertEqual(tuple(self.db.execute("SELECT kind, category, reviewed FROM movements").fetchone()),
                         ("purchase", "Libros", 0))
        self.assertEqual(reclassify(self.db, rules), 0)

    @settings(DB)
    @example("84001", 2500, 500)
    @given(st.from_regex(r"[1-9][0-9]{3,6}", fullmatch=True), st.integers(1, 8000), st.integers(1, 8000))
    def test_imported_classifications_win_over_payout_rules_on_later_rows(self, source, first, second):
        """7bdeb9f. Smallest input: PAYOUT 84001 -25.00 classified transfer_out, then a later -5.00."""
        self.use_ledger()
        assume(first != second)
        path = self.home / "rules.toml"
        path.write_text("""
[[rule]]
field = "transaction_type"
exact = "PAYOUT"
kind = "withdrawal"
category = "Retiros"
""", encoding="utf-8")
        rules = load_rules(path)
        early = csv_row(SOURCE_ID=source, TRANSACTION_TYPE="PAYOUT", TRANSACTION_DATE="2026-04-18T10:00:00-03:00",
                        SETTLEMENT_NET_AMOUNT=money_text(-first), DESCRIPTION="Giro ficticio")
        import_report(self.db, settlement_csv([early]), rules)
        self.assertEqual(self.db.execute("SELECT kind FROM movements").fetchone()[0], "withdrawal")
        batch = self.home / "manual.csv"
        batch.write_text(f"source_id,kind,category\n{source},transfer_out,Giros de prueba\n", encoding="utf-8")
        import_classifications(self.db, batch)
        later = csv_row(SOURCE_ID=source, TRANSACTION_TYPE="PAYOUT", TRANSACTION_DATE="2026-04-18T13:00:00Z",
                        SETTLEMENT_NET_AMOUNT=money_text(-second), DESCRIPTION="Segundo giro ficticio")
        import_report(self.db, settlement_csv([early, later]), rules)
        self.assertEqual(reclassify(self.db, rules), 0)
        rows = [tuple(row) for row in self.db.execute(
            "SELECT kind, category, reviewed FROM movements WHERE source=? ORDER BY amount", (source,))]
        self.assertEqual(rows, [("transfer_out", "Giros de prueba", 1), ("transfer_out", "Giros de prueba", 1)])

    @settings(DB)
    @example("72005")
    @given(st.from_regex(r"[1-9][0-9]{3,6}", fullmatch=True))
    def test_a_conflicting_classification_batch_changes_nothing(self, source):
        """3ef3c21 / 7bdeb9f. Two kinds for one source discard the whole batch."""
        self.use_ledger()
        import_report(self.db, settlement_csv([csv_row(SOURCE_ID=source, SETTLEMENT_NET_AMOUNT="-10.00")]), self.rules)
        before = snapshot(self.db)
        batch = self.home / "manual.csv"
        batch.write_text(f"source_id,kind,category\n{source},purchase,Uno\n{source},refund,Dos\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            import_classifications(self.db, batch)
        unknown = f"source_id,kind,category\n{source},purchase,Uno\n99999999,purchase,Dos\n"
        batch.write_text(unknown, encoding="utf-8")
        with self.assertRaises(ValueError):
            import_classifications(self.db, batch)
        self.assertEqual(snapshot(self.db), before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM movements WHERE reviewed").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM imported_classifications").fetchone()[0], 0)

    @settings(DB)
    @example(2, 30)
    @example(3, 0)
    @given(st.integers(0, 23), st.integers(0, 59))
    def test_daily_month_filter_uses_the_argentina_calendar(self, hour, minute):
        """3ef3c21. Smallest input: 2026-10-01T02:59:59Z is still September in Argentina."""
        self.use_ledger()
        stamp = datetime(2026, 10, 1, hour, minute, tzinfo=UTC)
        art_month = stamp.astimezone(ARGENTINA).strftime("%Y-%m")
        payload = settlement_csv([csv_row(SOURCE_ID="83001", TRANSACTION_DATE=stamp.isoformat().replace("+00:00", "Z"),
                                          SETTLEMENT_NET_AMOUNT="-1.00")])
        import_reports(self.db, [], self.rules, daily=[payload], daily_month="2026-10")
        count = self.db.execute("SELECT count(*) FROM movements").fetchone()[0]
        self.assertEqual(count, 1 if art_month == "2026-10" else 0)

    @settings(DB)
    @example(2, 30)
    @example(3, 30)
    @given(st.integers(0, 23), st.integers(0, 59))
    def test_posting_month_is_the_argentina_date(self, hour, minute):
        """efb6222. The report month is the posting timestamp in Argentina, not the UTC date."""
        self.use_ledger()
        stamp = datetime(2026, 5, 1, hour, minute, tzinfo=UTC)
        month = stamp.astimezone(ARGENTINA).strftime("%Y-%m")
        payload = settlement_csv([csv_row(SOURCE_ID=f"{hour:02d}{minute:02d}",
                                          TRANSACTION_DATE=stamp.isoformat().replace("+00:00", "Z"))])
        import_report(self.db, payload, self.rules)
        stored = self.db.execute("SELECT date FROM movements").fetchone()[0]
        self.assertTrue(stored.startswith(month))
        other = "2026-04" if month == "2026-05" else "2026-05"
        self.assertEqual(self.db.execute("SELECT count(*) FROM movements WHERE substr(date,1,7)=?", (other,)).fetchone()[0], 0)

    @settings(DB)
    @example(1200)
    @given(st.integers(1, 100_000))
    def test_the_same_yield_in_daily_and_monthly_is_counted_once(self, amount):
        """efb6222. Smallest input: 12.00 at 2026-12-01T00:30:00-03:00 imported from both reports."""
        self.use_ledger()
        row = csv_row(SOURCE_ID="91002", TRANSACTION_DATE="2026-12-01T00:30:00-03:00",
                      SETTLEMENT_NET_AMOUNT=money_text(amount))
        # payment_method_type is not part of the identity and does not block the yield heuristic.
        other = csv_row(**{**row, "PAYMENT_METHOD_TYPE": "account_money"})
        import_reports(self.db, [settlement_csv([other])], self.rules, daily=[settlement_csv([row])])
        import_reports(self.db, [settlement_csv([other])], self.rules, daily=[settlement_csv([row])])
        self.assertEqual(self.db.execute("SELECT count(*) FROM movements").fetchone()[0], 1)
        data = monthly_data(self.db, "2026-12")
        self.assertIn({"currency": "ARS", "kind": "yield", "category": "Rendimientos", "net_cents": amount},
                      data["other_movements"])

    @settings(DB)
    @example(1480, 200, 0, 2345, 1200, 500)
    @given(st.integers(200, 5000), st.integers(0, 400), st.integers(0, 400),
           st.integers(1, 5000), st.integers(0, 5000), st.integers(1, 4000))
    def test_monthly_totals_equal_the_included_movements(self, purchase, fee, refund, card_paid, matched, usd_paid):
        """3ef3c21 split account from cards. efb6222 drops laboral expenses and reimbursements."""
        self.use_ledger()
        matched = min(matched, card_paid)
        account = purchase + fee - refund
        stamp = "2026-04-15T12:00:00-03:00"

        def add(identity, source, amount, kind, category, spending="", income=""):
            self.db.execute("""
                INSERT INTO movements(
                    identity, source, date, event, amount, currency, description, kind, category, reviewed,
                    spending_impact, income_impact)
                VALUES (?,?,?,?,?,?,?,?,?,0,?,?)
            """, (identity, source, stamp, "SETTLEMENT", amount, "ARS", "", kind, category, spending, income))

        add("purchase", "comida", -purchase, "purchase", "Comida")
        if fee:
            add("fee", "comision", -fee, "fee", "Comisiones")
        if refund:
            add("refund", "vuelto", refund, "refund", "Devoluciones")
        add("laboral", "laboral", -1500, "purchase", "Laboral", "none", "none")
        add("reintegro", "reintegro", 800, "refund", "Reintegro", "", "none")
        add("yield", "rend", 1690, "yield", "Rendimientos", "none", "income")
        add("transfer", "envio", 300, "transfer_in", "Transferencias")
        add("pending", "pago", -400, None, None)
        add("mirror", "90001", -card_paid, "purchase", "Tarjeta")
        self.db.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,1)",
                        ("90001", stamp, "71", "ARS", card_paid, "Tarjeta", "credit_card"))
        self.db.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,1)",
                        ("90002", stamp, "72", "USD", usd_paid, "Luna", "credit_card"))
        if matched:
            self.db.execute("INSERT INTO statement_lines VALUES (?,?,?,?)", ("linea", "90001", matched, "ARS"))
        data = monthly_data(self.db, "2026-04")
        by_code = {row["currency"]: row for row in data["totals"]}
        self.assertEqual(by_code["ARS"]["account_cents"], account)
        self.assertEqual(by_code["ARS"]["to_add_cents"], card_paid - matched)
        self.assertEqual(by_code["ARS"]["matched_cents"], matched)
        self.assertEqual(by_code["ARS"]["total_cents"], account + card_paid)
        self.assertEqual(sum(row["amount_cents"] for row in data["categories"]), account)
        self.assertNotIn("Laboral", [row["category"] for row in data["categories"]])
        self.assertNotIn("Reintegro", [row["category"] for row in data["categories"]])
        self.assertEqual(by_code["USD"]["account_cents"], 0)
        self.assertEqual(by_code["USD"]["to_add_cents"], usd_paid)
        self.assertIn({"currency": "ARS", "kind": "yield", "category": "Rendimientos", "net_cents": 1690},
                      data["other_movements"])
        nets = {(row["category"], row["net_cents"]) for row in data["non_personal_movements"]}
        self.assertIn(("Laboral", -1500), nets)
        self.assertIn(("Reintegro", 800), nets)
        self.assertGreaterEqual(data["pending_movements"], 1)

    @settings(DB)
    @example(1200, 1145)
    @given(st.integers(1, 4000), st.integers(1, 4000))
    def test_reconciliation_batches_are_idempotent_and_atomic(self, first, second):
        """4fa82d8. Repeating a line is safe. A conflicting later line rolls back the whole file."""
        self.use_ledger()
        paid = first + second
        with self.db:
            self.db.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,1)",
                            ("71002", "2026-04-10T11:00:00-03:00", "71", "ARS", paid, "Cometas", "credit_card"))
        batch = self.home / "lines.csv"
        bad = (f"payment,line,amount,currency\n71002,Cuota-1,{money_text(first)},ARS\n"
               f"71002,Cuota-1,{money_text(first + 1)},ARS\n")
        batch.write_text(bad, encoding="utf-8")
        with self.assertRaises(ValueError):
            import_reconciliations(self.db, batch)
        self.assertEqual(self.db.execute("SELECT count(*) FROM statement_lines").fetchone()[0], 0)
        good = (f"payment,line,amount,currency\n71002,Cuota-1,{money_text(first)},ARS\n"
                f"71002,Cuota-2,{money_text(second)},ARS\n")
        batch.write_text(good, encoding="utf-8")
        import_reconciliations(self.db, batch)
        import_reconciliations(self.db, batch)
        self.assertEqual(self.db.execute("SELECT COALESCE(SUM(amount),0) FROM statement_lines").fetchone()[0], paid)
        self.assertEqual(self.db.execute("SELECT count(*) FROM statement_lines").fetchone()[0], 2)

    @settings(DB)
    @example(2345, 1000)
    @given(st.integers(1, 100_000), st.integers(0, 100_000))
    def test_a_failed_card_page_restores_the_previous_snapshot(self, old_paid, new_paid):
        """c813cd4 / 4fa82d8. A failure on the debit page must not deactivate the previous card snapshot."""
        self.use_ledger()
        with self.db:
            self.db.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,1)",
                            ("1", "2026-04-02T12:00:00-03:00", "71", "ARS", old_paid, "Vieja", "credit_card"))

        class Cards:
            def search_card_payments(self, payer, method, begin, end):
                if method == "credit_card":
                    return [{
                        "id": "2", "date_created": "2026-04-10T15:00:00-03:00", "issuer_id": "71",
                        "currency_id": "ARS", "transaction_details": {"total_paid_amount": money_text(new_paid)},
                        "description": "Nueva", "payment_type_id": "credit_card",
                    }]
                raise MercadoPagoError("second page failed")

        start = datetime(2026, 4, 1, tzinfo=ARGENTINA)
        with self.assertRaises(MercadoPagoError):
            sync_cards(self.db, Cards(), "430", start, datetime(2026, 4, 30, 23, 59, 59, tzinfo=ARGENTINA))
        rows = [tuple(row) for row in self.db.execute("SELECT id, paid, active FROM cards ORDER BY id")]
        self.assertEqual(rows, [("1", old_paid, 1)])

    @settings(DB)
    @given(st.integers(-5000, 5000))
    def test_an_invalid_later_report_rolls_the_import_back(self, amount):
        """4fa82d8. Smallest input: a valid settlement file followed by `bad` in the same batch."""
        self.use_ledger()
        payload = settlement_csv([csv_row(SETTLEMENT_NET_AMOUNT=money_text(amount))])
        with self.assertRaises(ValueError):
            import_reports(self.db, [payload, b"bad"], self.rules)
        self.assertEqual(self.db.execute("SELECT count(*) FROM movements").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM monthly_reports").fetchone()[0], 0)

    def test_enrichment_fills_missing_impact_without_clobbering_text(self):
        """3ef3c21. A row that already has a counterparty still receives a missing impact_kind."""
        self.use_ledger()
        calls = []

        def enrich(source):
            calls.append(source)
            return {"counterparty": "No debe pisar", "impact_kind": "loan_disbursement", "description": "No debe pisar"}

        payload = settlement_csv([csv_row(DESCRIPTION="Pago", COUNTERPARTY="Financiera Ámbar", IMPACT_KIND="")])
        import_reports(self.db, [payload], self.rules, enrich=enrich)
        row = self.db.execute("SELECT description, counterparty, impact_kind FROM movements").fetchone()
        self.assertEqual(tuple(row), ("Pago", "Financiera Ámbar", "loan_disbursement"))
        self.assertEqual(calls, ["72001"])

    @settings(DB)
    @example(71)
    @given(st.integers(1, 999))
    def test_issuer_codes_match_with_or_without_quotes(self, code):
        """4fa82d8 names, c1507a8 string keys. Smallest input: 71 = "Banco de cartón" against issuer id "71"."""
        self.use_ledger()
        stamp = "2026-04-10T11:00:00-03:00"
        self.db.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,1)",
                        (f"c{code}", stamp, str(code), "ARS", 1000, "Compra", "credit_card"))
        data = monthly_data(self.db, "2026-04", {code: "Banco de cartón"})
        card = data["cards"][0]
        self.assertEqual(card["issuer_id"], str(code))
        self.assertEqual(card["issuer"], "Banco de cartón")
        path = self.home / "rules.toml"
        path.write_text(f'[issuers]\n{code} = "Banco de cartón"\n"{code}9" = "Otro banco"\n', encoding="utf-8")
        loaded = load_issuers(path)
        self.assertEqual(loaded[str(code)], "Banco de cartón")
        self.assertEqual(loaded[f"{code}9"], "Otro banco")

    @settings(DB)
    @example("Materiales")
    @given(st.from_regex(r"[A-Za-z][A-Za-z ]{0,18}", fullmatch=True))
    def test_ag_imports_are_idempotent_and_skip_pending_and_unconfirmed(self, category):
        """efb6222. Confirmed rows apply once, pending and unconfirmed rows do not, unknown ids wait for sync."""
        self.use_ledger()
        import_report(self.db, settlement_csv([
            csv_row(SOURCE_ID="72005", SETTLEMENT_NET_AMOUNT="-10.00", DESCRIPTION="Tornillos"),
            csv_row(SOURCE_ID="72004", TRANSACTION_DATE="2026-04-18T11:00:00-03:00", SETTLEMENT_NET_AMOUNT="20.00"),
        ]), self.rules)
        batch = self.home / "ag.csv"
        batch.write_text(
            "source_movement_id,classification,category,impact_kind,ordinary_income_impact,confirmed\n"
            f"72005,purchase,{category},expense,none,1\n"
            f"72005,purchase,{category},expense,none,si\n"
            "72004,purchase,Descartado,pending,,1\n"
            "72002,withdrawal,Retiro,expense,,0\n"
            "99999,purchase,Futuro,expense,,1\n",
            encoding="utf-8")
        import_classifications(self.db, batch)
        first = snapshot(self.db)
        import_classifications(self.db, batch)
        self.assertEqual(snapshot(self.db), first)
        kept = self.db.execute("SELECT kind, reviewed FROM movements WHERE source='72004'").fetchone()
        self.assertEqual(tuple(kept), ("transfer_in", 0))
        applied = self.db.execute(
            "SELECT kind, category, reviewed, spending_impact FROM movements WHERE source='72005'").fetchone()
        self.assertEqual(tuple(applied), ("purchase", category, 1, "expense"))
        later = settlement_csv([csv_row(
            SOURCE_ID="99999", TRANSACTION_DATE="2026-04-19T12:00:00-03:00", SETTLEMENT_NET_AMOUNT="-4.00",
            DESCRIPTION="Compra futura")])
        import_report(self.db, later, ClassificationRules([]))
        arrived = self.db.execute(
            "SELECT kind, category, spending_impact, reviewed FROM movements WHERE source='99999'").fetchone()
        self.assertEqual(tuple(arrived), ("purchase", "Futuro", "expense", 1))

    def test_ag_sqlite_is_closed_after_reading(self):
        """aadcb6c / efb6222. The reader closes the SQLite file before returning."""
        self.use_ledger()
        proc = Path("/proc/self/fd")
        if not proc.is_dir():
            self.skipTest("file-descriptor check needs /proc/self/fd")
        path = self.home / "ag-close-check.sqlite3"
        connection = sqlite3_connect(path)
        try:
            connection.execute("""CREATE TABLE movements (
                source_movement_id TEXT, classification TEXT, category TEXT, confirmed INTEGER)""")
            connection.execute("INSERT INTO movements VALUES ('72005','purchase','Materiales',1)")
            connection.commit()
        finally:
            connection.close()
        load_classification_file(path)
        leaked = []
        for entry in proc.iterdir():
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if path.name in target:
                leaked.append(target)
        self.assertEqual(leaked, [])


def sqlite3_connect(path):
    import sqlite3
    return sqlite3.connect(path)
