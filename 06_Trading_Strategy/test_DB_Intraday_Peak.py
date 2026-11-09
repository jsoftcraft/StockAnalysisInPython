import sqlite3
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock, patch

from pymysql.connections import Connection as PyMySQLConnection
from pymysql.cursors import Cursor as PyMySQLCursor

from DB_Intraday_Peak import (
    KST, TARGET_TIMES, Connection, Cursor, DatabaseMinuteSource, MinuteBar, PeakTimeError,
    analyze_peak_time, ensure_before_market_open, prepare_peak_times, select_peak_time,
)


OPEN = datetime(2026, 11, 9, 9, tzinfo=KST)
NOW = OPEN - timedelta(minutes=30)
DAYS = tuple(date(2026, 10, 7) + timedelta(days=index)
             for index in range(31)
             if (date(2026, 10, 7) + timedelta(days=index)).weekday() < 5
             and index != 2)[-20:]


def bars():
    return [
        MinuteBar(day, at, 100, 120, 90, 110 if at == time(14) else 100, 10)
        for day in DAYS for at in TARGET_TIMES
    ]


def db_row(bar):
    return (bar.trade_date, timedelta(hours=bar.trade_time.hour,
                                     minutes=bar.trade_time.minute),
            bar.open, bar.high, bar.low, bar.close, bar.volume)


class MemorySource:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def get_minute_bars(self, code, start, end):
        self.calls.append((code, start, end))
        return iter(self.rows)


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []
        self.closed = False

    def execute(self, query, params):
        if not query.startswith("SELECT "):
            raise AssertionError("Only SELECT allowed")
        self.connection.queries.append((query, params))
        self.rows = next(self.connection.responses)

    def fetchmany(self, size):
        self.connection.fetch_sizes.append(size)
        return self.rows[:size]

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.queries = []
        self.fetch_sizes = []
        self.cursors = []

    def cursor(self):
        cursor = FakeCursor(self)
        self.cursors.append(cursor)
        return cursor


def reference_rows(days=DAYS):
    return [(day,) for day in reversed(days)]


def source(connection, **kwargs):
    return DatabaseMinuteSource(connection, now=lambda: NOW, **kwargs)


class StoredTargetHistoryTests(unittest.TestCase):
    def old_days(self, count=18):
        return tuple(date(2026, 10, 14) - timedelta(days=index)
                     for index in reversed(range(count)))

    def old_rows(self, days):
        return [db_row(replace(bar, trade_date=day))
                for day in days for bar in bars()[:12]]

    def test_operational_18_day_old_history_is_used_without_daily_reference(self):
        days = self.old_days()
        connection = FakeConnection(reference_rows(days), self.old_rows(days))
        result = analyze_peak_time("005930", source=source(connection), as_of=NOW)
        self.assertEqual(result.available_day_count, 18)
        self.assertEqual(result.valid_day_count, 18)
        self.assertEqual(result.last_data_date, date(2026, 10, 14))
        self.assertEqual(result.last_valid_date, date(2026, 10, 14))
        self.assertEqual(result.data_age_days, 26)
        self.assertTrue(result.is_stale)
        self.assertTrue(result.sample_valid)
        self.assertFalse(result.complete)
        self.assertEqual(result.peak_time, time(14))
        self.assertEqual(result.date_selection, "target_stored_minute_dates")
        self.assertTrue(any("stored_history_short" in r for r in result.incomplete_reasons))
        self.assertTrue(any("stale_history" in r for r in result.incomplete_reasons))
        self.assertEqual(connection.queries[0], (
            "SELECT DISTINCT date FROM minute_price WHERE code = %s AND date < %s "
            "ORDER BY date DESC LIMIT 20", ("005930", NOW.date())))
        self.assertTrue(all("daily_price" not in query for query, _ in connection.queries))

    def test_alphanumeric_codes_preserve_six_characters_including_leading_a(self):
        for code, expected in (
            ("00593A", "00593A"), ("A00593A", "00593A"),
            ("ABC123", "ABC123"), ("AABC123", "ABC123"),
            ("123ABC", "123ABC"), ("A005930", "005930"),
        ):
            connection = FakeConnection(reference_rows(DAYS[-1:]),
                                        list(map(db_row, bars()[-12:])))
            with self.subTest(code=code):
                result = analyze_peak_time(code, source=source(connection))
                self.assertEqual(result.code, expected)
                self.assertTrue(all(params[0] == expected
                                    for _, params in connection.queries))

    def test_empty_stored_history_reports_no_result_without_minute_query(self):
        connection = FakeConnection([])
        result = analyze_peak_time("ABC123", source=source(connection))
        self.assertEqual(len(connection.queries), 1)
        self.assertIsNone(result.last_data_date)
        self.assertIsNone(result.last_valid_date)
        self.assertIsNone(result.data_age_days)
        self.assertIsNone(result.peak_time)
        self.assertFalse(result.sample_valid)
        self.assertFalse(result.is_stale)
        self.assertTrue(result.incomplete_reasons)

    def test_incomplete_latest_day_reports_data_date_separate_from_last_valid(self):
        days = self.old_days()
        rows = self.old_rows(days)
        rows.pop()
        result = analyze_peak_time("ABC123", source=source(
            FakeConnection(reference_rows(days), rows)))
        self.assertEqual(result.valid_day_count, 17)
        self.assertEqual(result.last_data_date, days[-1])
        self.assertEqual(result.last_valid_date, days[-2])
        self.assertEqual(result.excluded_days[0].trade_date, days[-1])
        self.assertEqual(result.peak_time, time(14))

    def test_staleness_threshold_boundary_is_calendar_days_and_configurable(self):
        for age, stale in ((7, False), (8, True)):
            day = NOW.date() - timedelta(days=age)
            result = analyze_peak_time("ABC123", source=source(FakeConnection(
                [(day,)], self.old_rows((day,)))), stale_after_days=7)
            self.assertEqual(result.is_stale, stale)
            self.assertEqual(result.peak_time, time(14))

    def test_recent_incomplete_storage_cannot_mask_stale_valid_sample(self):
        for valid_age, stale in ((7, False), (8, True), (26, True)):
            valid_day = NOW.date() - timedelta(days=valid_age)
            recent_day = NOW.date() - timedelta(days=1)
            days = (valid_day, recent_day)
            rows = self.old_rows(days)[:-1]
            result = analyze_peak_time("ABC123", source=source(
                FakeConnection(reference_rows(days), rows)), stale_after_days=7)
            with self.subTest(valid_age=valid_age):
                self.assertEqual(result.last_data_date, recent_day)
                self.assertEqual(result.data_age_days, 1)
                self.assertEqual(result.last_valid_date, valid_day)
                self.assertEqual(result.valid_data_age_days, valid_age)
                self.assertEqual(result.is_stale, stale)
                reasons = [r for r in result.incomplete_reasons
                           if r.startswith("stale_history:")]
                self.assertEqual(bool(reasons), stale)
                if stale:
                    self.assertIn(f"last_valid_date={valid_day}", reasons[0])
                    self.assertIn(f"age={valid_age} calendar days", reasons[0])
                self.assertEqual(result.peak_time, time(14))

    def test_no_valid_dates_have_unknown_valid_age_not_storage_based_staleness(self):
        days = self.old_days(1)
        result = analyze_peak_time("ABC123", source=source(FakeConnection(
            reference_rows(days), self.old_rows(days)[:-1])))
        self.assertEqual(result.last_data_date, days[0])
        self.assertEqual(result.data_age_days, 26)
        self.assertIsNone(result.last_valid_date)
        self.assertIsNone(result.valid_data_age_days)
        self.assertFalse(result.is_stale)
        self.assertFalse(result.sample_valid)
        self.assertIsNone(result.peak_time)
        self.assertFalse(any(r.startswith("stale_history:") for r in result.incomplete_reasons))
        self.assertTrue(any("no_comparable_days" in r for r in result.incomplete_reasons))

    def test_single_stock_error_can_be_isolated_and_next_stock_analyzed(self):
        connection = FakeConnection(
            reference_rows(DAYS[-1:]), [db_row(replace(bars()[-1], close=0))],
            reference_rows(DAYS[-1:]), list(map(db_row, bars()[-12:])),
        )
        src = source(connection)
        with self.assertRaises(PeakTimeError):
            analyze_peak_time("ABC123", source=src)
        result = analyze_peak_time("00593A", source=src)
        self.assertEqual(result.code, "00593A")
        self.assertEqual(result.peak_time, time(14))
        self.assertEqual(src.query_count, 4)

    def test_default_batch_uses_target_dates_and_preopen_checks(self):
        days = self.old_days()
        connection = FakeConnection(reference_rows(days), self.old_rows(days))
        results = prepare_peak_times(
            ["ABC123"], market_open=OPEN, source=source(connection, deadline=OPEN))
        self.assertEqual(results[0].valid_day_count, 18)
        self.assertTrue(results[0].is_stale)
        self.assertTrue(all("daily_price" not in sql for sql, _ in connection.queries))
        with self.assertRaises(ValueError):
            analyze_peak_time("ABC123", source=source(FakeConnection()), market_open=OPEN)

    def test_stored_dates_reject_today_future_duplicates_and_invalid_shape(self):
        for rows in (
            [(NOW.date(),)], [(NOW.date() + timedelta(days=1),)],
            [(DAYS[-1],), (DAYS[-1],)], [(DAYS[0],), (DAYS[-1],)],
            [("2026-02-30",)], [(DAYS[-1], 1)],
        ):
            with self.subTest(rows=rows), self.assertRaises(PeakTimeError):
                analyze_peak_time("ABC123", source=source(FakeConnection(rows)))

    def test_single_stock_enforces_query_limit_deadline_and_threshold_validation(self):
        connection = FakeConnection(reference_rows(DAYS[-1:]))
        with self.assertRaisesRegex(PeakTimeError, "budget"):
            analyze_peak_time("ABC123", source=source(connection, max_queries=1))
        with self.assertRaisesRegex(PeakTimeError, "deadline"):
            analyze_peak_time("ABC123", source=source(FakeConnection(), deadline=NOW))
        for threshold in (0, -1, True):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                analyze_peak_time("ABC123", source=source(FakeConnection()),
                                  stale_after_days=threshold)


class PyMySQLCompatibilityTests(unittest.TestCase):
    def test_real_connection_and_cursor_satisfy_protocols_without_server_connection(self):
        connection: Connection = PyMySQLConnection(defer_connect=True)
        cursor: Cursor = connection.cursor()
        self.addCleanup(cursor.close)
        src = DatabaseMinuteSource(connection)
        self.assertIs(src.connection, connection)
        self.assertIsInstance(cursor, PyMySQLCursor)
        with patch.object(PyMySQLCursor, "execute", autospec=True, return_value=20) as execute:
            with patch.object(PyMySQLCursor, "fetchmany", autospec=True,
                              return_value=reference_rows()) as fetchmany:
                self.assertEqual(src.get_completed_trading_days("005930", as_of=NOW), DAYS)
        self.assertEqual(execute.call_args.args[2], ("005930", NOW.date()))
        self.assertEqual(fetchmany.call_args.args[1], 21)
        self.assertEqual(src.query_count, 1)


class AnalysisTests(unittest.TestCase):
    def select(self, rows=None, days=DAYS, now=NOW):
        return select_peak_time("A005930", days, source=MemorySource(
            bars() if rows is None else rows), as_of=now)

    def test_grid_normalization_and_result_shape(self):
        result = self.select()
        self.assertEqual(len(TARGET_TIMES), 12)
        self.assertEqual((TARGET_TIMES[0], TARGET_TIMES[-1]), (time(9, 30), time(15)))
        self.assertEqual(result.code, "005930")
        self.assertEqual(result.as_of, NOW.date())
        self.assertEqual(result.trading_days, DAYS)
        self.assertEqual(result.peak_time, time(14))
        self.assertEqual(len(result.mean_ratios), 12)
        self.assertAlmostEqual(dict(result.mean_ratios)[time(14)], 1.1)
        self.assertEqual(result.valid_day_count, 20)
        self.assertEqual(result.reference_day_count, 20)
        self.assertTrue(result.sample_valid)
        self.assertTrue(result.complete)
        self.assertEqual(result.incomplete_reasons, ())

    def test_normalize_each_day_not_raw_average_price(self):
        rows = []
        for index, day in enumerate(DAYS):
            base = 100 if index < 19 else 10000
            for at in TARGET_TIMES:
                close = base
                if at == time(10):
                    close = base * 12 // 10 if index < 19 else base
                if at == time(15):
                    close = base if index < 19 else base * 2
                rows.append(MinuteBar(day, at, base, max(base, close),
                                      min(base, close), close, 0))
        self.assertEqual(self.select(rows).peak_time, time(10))

    def test_ties_choose_earliest_time_even_with_reverse_rows(self):
        self.assertEqual(self.select([replace(bar, close=100)
                                     for bar in reversed(bars())]).peak_time, time(9, 30))
        self.assertEqual(self.select([
            replace(bar, close=110) if bar.trade_time == time(10) else bar
            for bar in bars()]).peak_time, time(10))

    def test_every_missing_observation_excludes_the_whole_day(self):
        original = bars()
        for index in range(240):
            with self.subTest(index=index):
                result = self.select(original[:index] + original[index + 1:])
                self.assertEqual(result.valid_day_count, 19)
                self.assertNotIn(original[index].trade_date, result.valid_trading_days)
                self.assertEqual(result.excluded_days[0].missing_times,
                                 (original[index].trade_time,))
                self.assertFalse(result.complete)
                self.assertTrue(result.sample_valid)
                self.assertEqual(result.peak_time, time(14))
                self.assertAlmostEqual(dict(result.mean_ratios)[time(14)], 1.1)
        empty = self.select([])
        self.assertEqual(empty.valid_day_count, 0)
        self.assertIsNone(empty.peak_time)
        self.assertFalse(empty.sample_valid)
        self.assertEqual(empty.mean_ratios, ())

    def test_twenty_dates_cannot_hide_a_missing_middle_session(self):
        missing = DAYS[9]
        rows = [bar for bar in bars() if bar.trade_date != missing]
        rows += [replace(bar, trade_date=DAYS[0] - timedelta(days=1))
                 for bar in bars()[:12]]
        self.assertEqual(len({bar.trade_date for bar in rows}), 20)
        result = self.select(rows)
        self.assertEqual(result.valid_day_count, 19)
        self.assertNotIn(missing, result.valid_trading_days)
        self.assertEqual(result.excluded_days[0].trade_date, missing)
        self.assertEqual(result.excluded_days[0].missing_times, TARGET_TIMES)
        self.assertTrue(any(str(missing) in reason for reason in result.incomplete_reasons))

    def test_today_future_and_old_bars_excluded(self):
        extra = [replace(bars()[0], trade_date=day, close=-1)
                 for day in (NOW.date(), NOW.date() + timedelta(days=1),
                             DAYS[0] - timedelta(days=1))]
        self.assertEqual(self.select(bars() + extra), self.select())

    def test_invalid_calendar_and_inputs(self):
        for days in (DAYS + (NOW.date(),), tuple(reversed(DAYS)),
                     DAYS[:-1] + (DAYS[-2],), DAYS[:-1] + (NOW.date(),),
                     DAYS[:-1] + (NOW,), DAYS[:-1] + (NOW.date() + timedelta(days=1),)):
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.select(days=days)
        for code in ("", "5930", "B005930", "005930;DROP TABLE minute_price"):
            with self.subTest(code=code), self.assertRaises(ValueError):
                select_peak_time(code, DAYS, source=MemorySource(bars()), as_of=NOW)
        with self.assertRaises(ValueError):
            self.select(now=NOW.replace(tzinfo=None))
        utc = datetime(2026, 11, 8, 23, tzinfo=timezone.utc)
        self.assertEqual(self.select(now=utc).as_of, date(2026, 11, 9))

    def test_invalid_ohlc_volume_timestamps_and_non_target_bars(self):
        cases = [
            {"close": 0}, {"close": -1}, {"close": float("inf")},
            {"open": float("nan")}, {"low": 101}, {"high": 99},
            {"close": True}, {"close": "100"}, {"close": 100.5},
            {"volume": -1}, {"volume": 0.5}, {"volume": Decimal("NaN")},
            {"trade_time": time(9, 30, 1)}, {"trade_date": "2026-02-30"},
            {"trade_date": NOW}, {"trade_time": time(9, 31), "close": -1},
        ]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(PeakTimeError):
                self.select([replace(bars()[0], **change)] + bars()[1:])

    def test_duplicates_non_calendar_dates_and_source_failures(self):
        with self.assertRaisesRegex(PeakTimeError, "duplicate"):
            self.select(bars() + bars()[:1])
        with self.assertRaisesRegex(PeakTimeError, "calendar"):
            self.select(bars() + [replace(bars()[0], trade_date=date(2026, 10, 31))])
        failing = Mock()
        failing.get_minute_bars.side_effect = OSError("read failed")
        with self.assertRaisesRegex(OSError, "read failed"):
            select_peak_time("005930", DAYS, source=failing, as_of=NOW)


class ShortHistoryTests(unittest.TestCase):
    def test_one_day_estimate_is_available_but_not_minimum_sample_valid(self):
        result = select_peak_time("005930", DAYS[-1:],
                                  source=MemorySource(bars()[-12:]), as_of=NOW)
        self.assertEqual(result.peak_time, time(14))
        self.assertEqual(result.reference_day_count, 1)
        self.assertEqual(result.valid_day_count, 1)
        self.assertEqual(result.valid_trading_days, DAYS[-1:])
        self.assertEqual(result.min_valid_days, 5)
        self.assertFalse(result.sample_valid)
        self.assertFalse(result.complete)
        self.assertTrue(any("reference_history_short" in r for r in result.incomplete_reasons))
        self.assertTrue(any("insufficient_sample" in r for r in result.incomplete_reasons))
        self.assertAlmostEqual(dict(result.mean_ratios)[time(14)], 1.1)

    def test_exact_minimum_boundary_and_configurable_policy(self):
        for count in (1, 4, 5, 6, 19, 20):
            for minimum in (1, 5, 20):
                with self.subTest(count=count, minimum=minimum):
                    result = select_peak_time(
                        "005930", DAYS[-count:],
                        source=MemorySource(bars()[-12 * count:]), as_of=NOW,
                        min_valid_days=minimum,
                    )
                    self.assertEqual(result.valid_day_count, count)
                    self.assertEqual(result.sample_valid, count >= minimum)
                    self.assertEqual(result.peak_time, time(14))
                    self.assertAlmostEqual(dict(result.mean_ratios)[time(14)], 1.1)

    def test_fair_comparison_excludes_extreme_incomplete_days_from_all_times(self):
        # A naive per-time average would incorrectly select 10:00 using day 2.
        rows = [bar for bar in bars() if bar.trade_date in DAYS[:2]]
        rows = [bar for bar in rows if not (
            bar.trade_date == DAYS[1] and bar.trade_time == time(15))]
        rows = [replace(bar, high=1000000, close=1000000)
                if bar.trade_date == DAYS[1] and bar.trade_time == time(10)
                else bar for bar in rows]
        result = select_peak_time("005930", DAYS[:2],
                                  source=MemorySource(rows), as_of=NOW)
        self.assertEqual(result.valid_trading_days, DAYS[:1])
        self.assertEqual(result.peak_time, time(14))
        self.assertEqual(dict(result.mean_ratios)[time(10)], 1)
        self.assertAlmostEqual(dict(result.mean_ratios)[time(14)], 1.1)

    def test_missing_baseline_excludes_day_not_uses_another_baseline(self):
        rows = [bar for bar in bars() if bar.trade_time != time(9, 30)]
        result = select_peak_time("005930", DAYS, source=MemorySource(rows), as_of=NOW)
        self.assertEqual(result.valid_day_count, 0)
        self.assertIsNone(result.peak_time)
        self.assertEqual(len(result.excluded_days), 20)
        self.assertTrue(all(day.missing_times == (time(9, 30),)
                            for day in result.excluded_days))
        self.assertTrue(any("no_comparable_days" in r for r in result.incomplete_reasons))

    def test_no_common_complete_days_never_compares_disjoint_date_sets(self):
        rows = [bar for bar in bars() if bar.trade_date in DAYS[:2] and not (
            (bar.trade_date == DAYS[0] and bar.trade_time == time(10))
            or (bar.trade_date == DAYS[1] and bar.trade_time == time(14)))]
        result = select_peak_time("005930", DAYS[:2], source=MemorySource(rows), as_of=NOW)
        self.assertIsNone(result.peak_time)
        self.assertEqual(result.mean_ratios, ())
        self.assertFalse(result.sample_valid)

    def test_empty_reference_does_not_query_minutes_or_invent_dates(self):
        connection = FakeConnection([])
        src = source(connection, deadline=OPEN)
        result, = prepare_peak_times(["005930"], "069500", market_open=OPEN, source=src)
        self.assertEqual(src.query_count, 1)
        self.assertEqual(result.reference_day_count, 0)
        self.assertEqual(result.valid_day_count, 0)
        self.assertIsNone(result.peak_time)
        self.assertFalse(result.sample_valid)
        self.assertTrue(result.incomplete_reasons)

    def test_short_db_reference_and_short_target_flow_through_batch(self):
        connection = FakeConnection(
            reference_rows(DAYS[-6:]), list(map(db_row, bars()[-12 * 5:])),
            list(map(db_row, bars()[-12 * 4:])),
        )
        results = prepare_peak_times(
            ["005930", "000660"], "069500", market_open=OPEN,
            source=source(connection, deadline=OPEN),
            expected_last_session=DAYS[-1], min_valid_days=5,
        )
        self.assertEqual([r.reference_day_count for r in results], [6, 6])
        self.assertEqual([r.valid_day_count for r in results], [5, 4])
        self.assertEqual([r.sample_valid for r in results], [True, False])
        self.assertEqual([r.peak_time for r in results], [time(14), time(14)])
        self.assertEqual(len(results[0].excluded_days), 1)
        self.assertEqual(len(results[1].excluded_days), 2)

    def test_short_reference_does_not_disable_freshness_or_corruption_checks(self):
        with self.assertRaisesRegex(PeakTimeError, "stale"):
            source(FakeConnection(reference_rows(DAYS[-3:-1]))).get_completed_trading_days(
                "069500", expected_last_session=DAYS[-1])
        with self.assertRaisesRegex(PeakTimeError, "stale"):
            source(FakeConnection([])).get_completed_trading_days(
                "069500", expected_last_session=DAYS[-1])
        with self.assertRaisesRegex(PeakTimeError, "invalid OHLC"):
            select_peak_time("005930", DAYS[-1:],
                             source=MemorySource([replace(bar, close=0)
                                                  for bar in bars()[-12:]]), as_of=NOW)

    def test_invalid_minimum_rejected_before_io_for_both_entrypoints(self):
        connection = FakeConnection()
        for minimum in (0, -1, True, 1.5, 21):
            with self.subTest(minimum=minimum):
                with self.assertRaises(ValueError):
                    select_peak_time("005930", DAYS, source=MemorySource(bars()),
                                     as_of=NOW, min_valid_days=minimum)  # pyright: ignore[reportArgumentType]
                with self.assertRaises(ValueError):
                    prepare_peak_times(
                        ["005930"], "069500", market_open=OPEN,
                        source=source(connection, deadline=OPEN),
                        min_valid_days=minimum)  # pyright: ignore[reportArgumentType]
        self.assertEqual(connection.queries, [])


class DatabaseTests(unittest.TestCase):
    def test_extended_hours_ignored_by_source_before_price_conversion(self):
        extra = [
            (DAYS[-1], timedelta(hours=8, minutes=59), None, None, None, None, None),
            (DAYS[-1], timedelta(hours=15, minutes=31), -1, -1, -1, -1, -1),
            (DAYS[-1], timedelta(hours=18), 999999, 999999, 999999, 999999, 0),
        ]
        src = source(FakeConnection(extra + list(map(db_row, bars())) + extra))
        result = select_peak_time("005930", DAYS, source=src, as_of=NOW)
        expected = select_peak_time("005930", DAYS, source=MemorySource(bars()), as_of=NOW)
        self.assertEqual(result, expected)

    def test_extended_hours_ignored_with_injected_source_and_regular_boundaries_validated(self):
        extra = [replace(bars()[0], trade_time=at, close=-1)
                 for at in (time(0), time(8, 59), time(15, 31), time(18), time(23, 59))]
        expected = select_peak_time("005930", DAYS, source=MemorySource(bars()), as_of=NOW)
        result = select_peak_time("005930", DAYS,
                                  source=MemorySource(extra + bars() + extra), as_of=NOW)
        self.assertEqual(result, expected)
        for at in (time(9), time(15, 30)):
            with self.subTest(at=at), self.assertRaises(PeakTimeError):
                select_peak_time("005930", DAYS, source=MemorySource(
                    bars() + [replace(bars()[0], trade_time=at, close=-1)]), as_of=NOW)

    def test_twenty_days_of_470_rows_with_extended_hours_fit_default_limit(self):
        rows = []
        for day in DAYS:
            for minute in range(8 * 60, 8 * 60 + 470):
                at = time(minute // 60, minute % 60)
                close = 110 if at == time(14) else 100
                rows.append((day, timedelta(minutes=minute), 100, 120, 90, close, 10))
        self.assertEqual(len(rows), 9400)
        src = source(FakeConnection(reference_rows(), rows))
        result = analyze_peak_time("005930", source=src)
        self.assertEqual(result.valid_day_count, 20)
        self.assertEqual(result.peak_time, time(14))
        self.assertAlmostEqual(dict(result.mean_ratios)[time(14)], 1.1)

    def test_queries_match_schema_are_parameterized_selects_and_close_cursors(self):
        connection = FakeConnection(reference_rows(), list(map(db_row, bars())))
        src = source(connection, deadline=OPEN)
        result = prepare_peak_times(
            ["A005930"], "A069500", market_open=OPEN, source=src,
            expected_last_session=DAYS[-1])
        self.assertEqual(result[0].peak_time, time(14))
        self.assertEqual(src.query_count, 2)
        self.assertEqual(connection.queries[0], (
            "SELECT date FROM daily_price WHERE code = %s AND date < %s "
            "ORDER BY date DESC LIMIT 20", ("069500", NOW.date())))
        self.assertEqual(connection.queries[1], (
            "SELECT date, trade_time, open, high, low, close, volume "
            "FROM minute_price WHERE code = %s AND date BETWEEN %s AND %s "
            "ORDER BY date, trade_time LIMIT %s",
            ("005930", DAYS[0], DAYS[-1], 10001)))
        self.assertEqual(connection.fetch_sizes, [21, 10001])
        self.assertTrue(all(cursor.closed for cursor in connection.cursors))

    def test_batch_reference_once_shared_dates_and_query_budget(self):
        connection = FakeConnection(reference_rows(), list(map(db_row, bars())),
                                    list(map(db_row, bars())))
        src = source(connection, deadline=OPEN, max_queries=3)
        results = prepare_peak_times(["005930", "000660"], "069500",
                                     market_open=OPEN, source=src)
        self.assertEqual([result.code for result in results], ["005930", "000660"])
        self.assertTrue(all(result.trading_days == DAYS for result in results))
        self.assertEqual(src.query_count, 3)
        with self.assertRaisesRegex(PeakTimeError, "budget"):
            src.get_completed_trading_days("069500")
        self.assertEqual(len(connection.queries), 3)

    def test_native_pymysql_date_and_timedelta_and_alternate_driver_types(self):
        for convert in (
            lambda bar: db_row(bar),
            lambda bar: (bar.trade_date.isoformat(), bar.trade_time.isoformat(),
                         bar.open, bar.high, bar.low, bar.close, bar.volume),
            lambda bar: (bar.trade_date, bar.trade_time,
                         Decimal(bar.open), Decimal(bar.high), Decimal(bar.low),
                         Decimal(bar.close), Decimal(bar.volume)),
        ):
            with self.subTest(convert=convert):
                src = source(FakeConnection([convert(bar) for bar in bars()]))
                self.assertEqual(select_peak_time("005930", DAYS, source=src,
                                                  as_of=NOW).peak_time, time(14))

    def test_row_limit_fails_instead_of_truncating(self):
        connection = FakeConnection(list(map(db_row, bars())))
        src = source(connection, max_rows=239)
        with self.assertRaisesRegex(PeakTimeError, "row limit"):
            list(src.get_minute_bars("005930", DAYS[0], DAYS[-1]))
        self.assertEqual(connection.queries[0][1][-1], 240)
        self.assertEqual(connection.fetch_sizes, [240])
        self.assertTrue(connection.cursors[0].closed)

    def test_bad_reference_stale_duplicate_future_and_shape(self):
        for rows in (list(reversed(reference_rows())), [(NOW.date(),)] + reference_rows()[1:],
                     [("2026-02-30",)] + reference_rows()[1:], [(DAYS[-1], 1)]):
            src = source(FakeConnection(rows))
            with self.subTest(rows=len(rows)), self.assertRaises(PeakTimeError):
                src.get_completed_trading_days("069500")
        duplicate = reference_rows()
        duplicate[1] = duplicate[0]
        with self.assertRaisesRegex(PeakTimeError, "duplicate"):
            source(FakeConnection(duplicate)).get_completed_trading_days("069500")
        with self.assertRaisesRegex(PeakTimeError, "stale"):
            source(FakeConnection(reference_rows())).get_completed_trading_days(
                "069500", expected_last_session=date(2026, 11, 8))

    def test_invalid_db_time_values_and_row_shapes(self):
        for value in (timedelta(days=-1), timedelta(days=1), timedelta(seconds=1),
                      timedelta(microseconds=1), "25:00:00", "09:30:01", "09:30",
                      time(9, 30, tzinfo=KST), None):
            invalid_time_row: list[object] = list(db_row(bars()[0]))
            invalid_time_row[1] = value
            with self.subTest(value=value), self.assertRaises(PeakTimeError):
                list(source(FakeConnection([tuple(invalid_time_row)])).get_minute_bars(
                    "005930", DAYS[0], DAYS[-1]))
        for row in ((DAYS[0],), (), db_row(bars()[0]) + (123,)):
            with self.subTest(row=row), self.assertRaises(PeakTimeError):
                list(source(FakeConnection([row])).get_minute_bars(
                    "005930", DAYS[0], DAYS[-1]))

    def test_query_errors_propagate_count_attempt_and_close_cursor_no_retry(self):
        connection = FakeConnection()
        cursor = FakeCursor(connection)
        cursor.execute = Mock(side_effect=OSError("DB unavailable"))
        connection.cursor = Mock(return_value=cursor)
        src = source(connection, max_queries=1)
        with self.assertRaisesRegex(OSError, "DB unavailable"):
            src.get_completed_trading_days("069500")
        self.assertEqual(src.query_count, 1)
        self.assertTrue(cursor.closed)
        with self.assertRaisesRegex(PeakTimeError, "budget"):
            src.get_completed_trading_days("069500")
        cursor.execute.assert_called_once()

    def test_fetch_errors_also_propagate_and_close_cursor(self):
        connection = FakeConnection(reference_rows())
        cursor = FakeCursor(connection)
        cursor.fetchmany = Mock(side_effect=OSError("fetch failed"))
        connection.cursor = Mock(return_value=cursor)
        with self.assertRaisesRegex(OSError, "fetch failed"):
            source(connection).get_completed_trading_days("069500")
        self.assertTrue(cursor.closed)

    def test_batch_reports_second_stock_missing_day_without_hiding_first(self):
        connection = FakeConnection(reference_rows(), list(map(db_row, bars())),
                                    list(map(db_row, bars()[12:])))
        results = prepare_peak_times(["005930", "000660"], "069500", market_open=OPEN,
                                     source=source(connection, deadline=OPEN))
        self.assertEqual([result.valid_day_count for result in results], [20, 19])
        self.assertTrue(results[0].complete)
        self.assertFalse(results[1].complete)
        self.assertTrue(results[1].incomplete_reasons)

    def test_invalid_limits_calendar_and_range_do_not_query(self):
        connection = FakeConnection()
        for limit in (0, -1, True, 0.5):
            for name in ("max_queries", "max_rows"):
                with self.subTest(name=name, limit=limit), self.assertRaises(ValueError):
                    source(connection, **{name: limit})
        src = source(connection)
        for expected in (NOW.date(), NOW, NOW.date() + timedelta(days=1)):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                src.get_completed_trading_days("069500", expected_last_session=expected)
        with self.assertRaises(ValueError):
            list(src.get_minute_bars("005930", DAYS[-1], DAYS[0]))
        self.assertEqual(connection.queries, [])


class DeadlineTests(unittest.TestCase):
    def test_same_session_preopen_boundary_and_delayed_open(self):
        ensure_before_market_open(OPEN, now=NOW.astimezone(timezone.utc))
        ensure_before_market_open(OPEN.replace(hour=10), now=OPEN)
        for now in (OPEN, OPEN + timedelta(seconds=1), NOW - timedelta(days=1)):
            with self.subTest(now=now), self.assertRaises(PeakTimeError):
                ensure_before_market_open(OPEN, now=now)
        with self.assertRaises(ValueError):
            ensure_before_market_open(OPEN.replace(tzinfo=None), now=NOW)

    def test_no_query_at_deadline_or_after_open(self):
        for now in (OPEN, OPEN + timedelta(seconds=1)):
            connection = FakeConnection()
            src = DatabaseMinuteSource(connection, deadline=OPEN, now=lambda: now)
            with self.subTest(now=now), self.assertRaises(PeakTimeError):
                prepare_peak_times(["005930"], "069500", market_open=OPEN, source=src)
            self.assertEqual(connection.queries, [])

    def test_late_execute_or_fetch_response_is_rejected(self):
        for operation in ("execute", "fetchmany"):
            connection = FakeConnection(reference_rows())
            cursor = FakeCursor(connection)
            connection.cursor = Mock(return_value=cursor)
            current = [NOW]
            original = getattr(cursor, operation)

            def late(*args):
                result = original(*args)
                current[0] = OPEN
                return result

            setattr(cursor, operation, late)
            src = DatabaseMinuteSource(connection, deadline=OPEN, now=lambda: current[0])
            with self.subTest(operation=operation), self.assertRaisesRegex(
                PeakTimeError, "deadline"):
                src.get_completed_trading_days("069500")
            self.assertTrue(cursor.closed)
            self.assertEqual(src.query_count, 1)

    def test_final_computation_deadline_check(self):
        connection = FakeConnection(reference_rows(), list(map(db_row, bars())))
        current = [NOW]
        src = DatabaseMinuteSource(connection, deadline=OPEN, now=lambda: current[0])

        def late_analysis(*args, **kwargs):
            result = select_peak_time(*args, **kwargs)
            current[0] = OPEN
            return result

        with patch("DB_Intraday_Peak.select_peak_time", side_effect=late_analysis):
            with self.assertRaisesRegex(PeakTimeError, "deadline"):
                prepare_peak_times(["005930"], "069500", market_open=OPEN, source=src)

    def test_batch_requires_deadline_and_valid_codes(self):
        for deadline in (None, OPEN + timedelta(seconds=1)):
            with self.subTest(deadline=deadline), self.assertRaises(ValueError):
                prepare_peak_times(["005930"], "069500", market_open=OPEN,
                                   source=source(FakeConnection(), deadline=deadline))
        for codes in ([], ["005930", "A005930"], ["invalid"]):
            with self.subTest(codes=codes), self.assertRaises(ValueError):
                prepare_peak_times(codes, "069500", market_open=OPEN,
                                   source=source(FakeConnection(), deadline=OPEN))
        with self.assertRaises(ValueError):
            source(FakeConnection(), deadline=OPEN.replace(tzinfo=None))
        src = source(FakeConnection(), deadline=NOW)
        with self.assertRaisesRegex(PeakTimeError, "deadline"):
            prepare_peak_times(["005930"], "069500", market_open=OPEN, source=src)


class SqliteReadOnlyIntegrationTests(unittest.TestCase):
    def test_real_selects_on_memory_db_with_writes_disabled(self):
        # Fixtures only: never connect to the user's database.
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            "CREATE TABLE daily_price (code TEXT, date TEXT, PRIMARY KEY(code, date));"
            "CREATE TABLE minute_price (code TEXT, date TEXT, trade_time TEXT,"
            "open INTEGER, high INTEGER, low INTEGER, close INTEGER, volume INTEGER,"
            "PRIMARY KEY(code, date, trade_time));"
        )
        db.executemany("INSERT INTO daily_price VALUES (?, ?)",
                       [("069500", day.isoformat()) for day in DAYS]
                       + [("069500", NOW.date().isoformat()),
                          ("069500", (NOW.date() + timedelta(days=1)).isoformat())])
        db.executemany("INSERT INTO minute_price VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       [("005930", bar.trade_date.isoformat(), bar.trade_time.isoformat(),
                         bar.open, bar.high, bar.low, bar.close, bar.volume)
                        for bar in bars()])
        db.commit()
        db.execute("PRAGMA query_only = ON")
        queries = []

        class AdapterCursor:
            def __init__(self):
                self.cursor = db.cursor()

            def execute(self, query, params):
                if not query.startswith("SELECT "):
                    raise AssertionError("Non-read SQL")
                queries.append(query)
                self.cursor.execute(query.replace("%s", "?"), params)

            def fetchmany(self, size):
                return self.cursor.fetchmany(size)

            def close(self):
                self.cursor.close()

        class AdapterConnection:
            def cursor(self):
                return AdapterCursor()

        src = source(AdapterConnection(), deadline=OPEN)
        result = prepare_peak_times(["A005930"], "A069500", market_open=OPEN,
                                    source=src, expected_last_session=DAYS[-1])
        self.assertEqual(result[0].peak_time, time(14))
        self.assertEqual(result[0].trading_days, DAYS)
        self.assertEqual(len(queries), 2)
        target_result = analyze_peak_time("A005930", source=src, as_of=NOW,
                                         market_open=OPEN)
        self.assertEqual(target_result.peak_time, time(14))
        self.assertEqual(target_result.valid_day_count, 20)
        self.assertEqual(target_result.date_selection, "target_stored_minute_dates")
        self.assertEqual(len(queries), 4)
        self.assertIn("SELECT DISTINCT date FROM minute_price", queries[2])
        self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
