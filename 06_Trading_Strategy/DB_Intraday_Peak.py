"""Read-only peak-time analysis of already collected Investar DB history.

Schema: daily_price(code, date, ...); minute_price(code, date, trade_time,
open, high, low, close, volume). Codes are stored without the CREON A prefix.
No connection factory, collector import, COM, schema initialization, repair,
transaction changes or orders are permitted here. Inject an existing DB-API
connection, preferably using a SELECT-only account and driver read_timeout.

Prefer analyze_peak_time: use the target stock's latest stored minute dates,
even when those records are old. It never requires current daily_price dates.
An optional reference-calendar batch mode remains available for stricter use.
Reference history is not an authoritative exchange calendar: verify freshness
with expected_last_session or supply independently verified dates to
select_peak_time. A missing reference day itself needs an external calendar
to detect. Short history is reported explicitly, never disguised as 20 days.
Previous-result persistence/reuse belongs to the caller, not this module.
"""

import math
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Callable, Iterable, Optional, Protocol, Sequence, Tuple


KST = timezone(timedelta(hours=9))
TARGET_TIMES = tuple(time(hour, minute)
                     for hour in range(9, 16)
                     for minute in (0, 30)
                     if time(9, 30) <= time(hour, minute) <= time(15))


class PeakTimeError(RuntimeError):
    """Unusable or late history; disable the signal and report the failure."""


@dataclass(frozen=True)
class MinuteBar:
    trade_date: date
    trade_time: time
    open: int
    high: int
    low: int
    close: int
    volume: int


@dataclass(frozen=True)
class ExcludedDay:
    trade_date: date
    missing_times: Tuple[time, ...]


@dataclass(frozen=True)
class PeakTimeResult:
    code: str
    as_of: date
    trading_days: Tuple[date, ...]
    peak_time: Optional[time]
    mean_ratios: Tuple[Tuple[time, float], ...]
    valid_trading_days: Tuple[date, ...]
    excluded_days: Tuple[ExcludedDay, ...]
    min_valid_days: int
    incomplete_reasons: Tuple[str, ...]
    stale_after_days: int = 7
    date_selection: str = "supplied_calendar"

    @property
    def available_day_count(self) -> int:
        return len(self.trading_days)

    @property
    def last_data_date(self) -> Optional[date]:
        return self.trading_days[-1] if self.trading_days else None

    @property
    def last_valid_date(self) -> Optional[date]:
        return self.valid_trading_days[-1] if self.valid_trading_days else None

    @property
    def data_age_days(self) -> Optional[int]:
        latest = self.last_data_date
        return (self.as_of - latest).days if latest is not None else None

    @property
    def valid_data_age_days(self) -> Optional[int]:
        latest = self.last_valid_date
        return (self.as_of - latest).days if latest is not None else None

    @property
    def is_stale(self) -> bool:
        age = self.valid_data_age_days
        return age is not None and age > self.stale_after_days

    @property
    def valid_day_count(self) -> int:
        return len(self.valid_trading_days)

    @property
    def reference_day_count(self) -> int:
        return len(self.trading_days)

    @property
    def sample_valid(self) -> bool:
        """Only a sample-size gate, NOT authorization or proof of trading safety."""
        return self.peak_time is not None and self.valid_day_count >= self.min_valid_days

    @property
    def complete(self) -> bool:
        return self.reference_day_count == 20 and self.valid_day_count == 20


class Cursor(Protocol):
    def execute(self, query: str, params: Tuple[object, ...], /) -> object: ...
    def fetchmany(self, size: int, /) -> Sequence[Tuple[object, ...]]: ...
    def close(self) -> None: ...


class Connection(Protocol):
    def cursor(self) -> Cursor: ...


class MinuteSource(Protocol):
    def get_minute_bars(
        self, code: str, start: date, end: date,
    ) -> Iterable[MinuteBar]: ...


def _code(code: str) -> str:
    if not isinstance(code, str):
        raise ValueError("code must be six uppercase alphanumeric characters")
    if re.fullmatch(r"[0-9A-Z]{6}", code):
        return code
    if re.fullmatch(r"A[0-9A-Z]{6}", code):
        return code[1:]
    raise ValueError("code must be six uppercase alphanumeric characters, optionally A-prefixed")


def _aware(value: datetime) -> datetime:
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() is None):
        raise ValueError("timestamp must be a timezone-aware datetime")
    return value.astimezone(KST)


def _positive_limit(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _integer(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise PeakTimeError(f"Invalid {label}: {value!r}")
    if ((isinstance(value, float) and not math.isfinite(value))
            or (isinstance(value, Decimal) and not value.is_finite())):
        raise PeakTimeError(f"Invalid {label}: {value!r}")
    number = int(value)
    if number != value:
        raise PeakTimeError(f"Non-integral {label}: {value!r}")
    return number


def _db_date(value: object) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise PeakTimeError(f"Invalid DB date: {value!r}") from exc
    raise PeakTimeError(f"Invalid DB date: {value!r}")


def _db_time(value: object) -> time:
    # PyMySQL returns SQL TIME as timedelta, other DB-API drivers use time.
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
        if not 0 <= seconds < 86400 or seconds % 60:
            raise PeakTimeError(f"Invalid DB minute time: {value!r}")
        return time(int(seconds) // 3600, int(seconds) % 3600 // 60)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{2}:[0-9]{2}:00", value):
        try:
            value = time.fromisoformat(value)
        except ValueError as exc:
            raise PeakTimeError(f"Invalid DB minute time: {value!r}") from exc
    if (isinstance(value, time) and value.tzinfo is None
            and value.second == 0 and value.microsecond == 0):
        return value
    raise PeakTimeError(f"Invalid DB minute time: {value!r}")


def ensure_before_market_open(
    market_open: datetime, *, now: Optional[datetime] = None,
) -> None:
    """Check same-session completion; use the actual (possibly delayed) open."""
    opening = _aware(market_open)
    current = _aware(datetime.now(KST) if now is None else now)
    if current.date() != opening.date() or current >= opening:
        raise PeakTimeError(f"Not before this session's market open: {current}, {opening}")


class DatabaseMinuteSource:
    """Only parameterized SELECTs on an injected, caller-owned connection.

    max_queries is a lifetime budget including failed execute attempts. Each
    minute query has a SQL LIMIT and bounded fetch; exceeding max_rows fails.
    deadline is checked before/after execute, fetch and decoding. A blocking
    driver call cannot be interrupted; late responses are rejected. Configure
    the connection's read timeout externally for a hard I/O wait bound.
    """

    def __init__(
        self, connection: Connection, *, max_queries: int = 100,
        max_rows: int = 10000, deadline: Optional[datetime] = None,
        now: Callable[[], datetime] = lambda: datetime.now(KST),
    ):
        self.connection = connection
        self.max_queries = _positive_limit(max_queries, "max_queries")
        self.max_rows = _positive_limit(max_rows, "max_rows")
        self.deadline = None if deadline is None else _aware(deadline)
        self.now = now
        self._query_count = 0

    @property
    def query_count(self) -> int:
        return self._query_count

    def check_deadline(self) -> None:
        if self.deadline is not None and _aware(self.now()) >= self.deadline:
            raise PeakTimeError(f"DB history deadline reached: {self.deadline}")

    def _select(
        self, query: str, params: Tuple[object, ...], limit: int,
    ) -> Sequence[Tuple[object, ...]]:
        self.check_deadline()
        if self.query_count >= self.max_queries:
            raise PeakTimeError(f"DB query budget exhausted ({self.max_queries})")
        cursor = self.connection.cursor()
        try:
            self.check_deadline()
            self._query_count += 1
            cursor.execute(query, params)
            self.check_deadline()
            rows = cursor.fetchmany(limit + 1)
            self.check_deadline()
            if len(rows) > limit:
                raise PeakTimeError(f"DB history row limit exceeded ({limit})")
            return rows
        finally:
            cursor.close()

    def get_available_minute_days(
        self, code: str, *, as_of: Optional[datetime] = None,
    ) -> Tuple[date, ...]:
        """Latest <=20 distinct stored target dates; no lower age bound.

        These are observed dates, NOT proof of a consecutive exchange calendar.
        No older replacement is requested when a selected day is incomplete.
        """
        code = _code(code)
        today = _aware(self.now() if as_of is None else as_of).date()
        rows = self._select(
            "SELECT DISTINCT date FROM minute_price WHERE code = %s AND date < %s "
            "ORDER BY date DESC LIMIT 20", (code, today), 20,
        )
        days = []
        for row in rows:
            self.check_deadline()
            if len(row) != 1:
                raise PeakTimeError("Invalid minute date row shape")
            day = _db_date(row[0])
            if day >= today or (days and day >= days[-1]):
                raise PeakTimeError("Invalid/duplicate/unordered minute dates")
            days.append(day)
        self.check_deadline()
        return tuple(reversed(days))

    def get_completed_trading_days(
        self, reference_code: str, *, as_of: Optional[datetime] = None,
        expected_last_session: Optional[date] = None,
    ) -> Tuple[date, ...]:
        """Read up to 20 reference dates before KST today; shortage is allowed."""
        code = _code(reference_code)
        today = _aware(self.now() if as_of is None else as_of).date()
        if expected_last_session is not None and (
            type(expected_last_session) is not date or expected_last_session >= today
        ):
            raise ValueError("expected_last_session must be a completed date")
        rows = self._select(
            "SELECT date FROM daily_price WHERE code = %s AND date < %s "
            "ORDER BY date DESC LIMIT 20",
            (code, today), 20,
        )
        days = []
        for row in rows:
            self.check_deadline()
            if len(row) != 1:
                raise PeakTimeError("Invalid daily_price row shape")
            day = _db_date(row[0])
            if day >= today or (days and day >= days[-1]):
                raise PeakTimeError("Invalid/duplicate/unordered reference dates")
            days.append(day)
        if expected_last_session is not None and (
            not days or days[0] != expected_last_session
        ):
            raise PeakTimeError(
                f"{code} stale reference: latest {days[0] if days else None}, "
                f"expected {expected_last_session}"
            )
        self.check_deadline()
        return tuple(reversed(days))

    def get_minute_bars(
        self, code: str, start: date, end: date,
    ) -> Iterable[MinuteBar]:
        """Ignore valid extended-hours timestamps before OHLC conversion."""
        code = _code(code)
        if type(start) is not date or type(end) is not date or start > end:
            raise ValueError("start/end must be ascending dates")
        rows = self._select(
            "SELECT date, trade_time, open, high, low, close, volume "
            "FROM minute_price WHERE code = %s AND date BETWEEN %s AND %s "
            "ORDER BY date, trade_time LIMIT %s",
            (code, start, end, self.max_rows + 1), self.max_rows,
        )
        for row in rows:
            self.check_deadline()
            if len(row) != 7:
                raise PeakTimeError("Invalid minute_price row shape")
            day = _db_date(row[0])
            at = _db_time(row[1])
            if not time(9) <= at <= time(15, 30):
                continue
            yield MinuteBar(
                day, at,
                *(_integer(value, name) for value, name in zip(
                    row[2:], ("open", "high", "low", "close", "volume"))),
            )
        self.check_deadline()


def select_peak_time(
    code: str, completed_trading_days: Sequence[date], *,
    source: MinuteSource, as_of: Optional[datetime] = None,
    min_valid_days: int = 5,
    stale_after_days: int = 7,
) -> PeakTimeResult:
    """Exact 1-minute closes at 09:30..15:00 every 30 minutes, never filled.

    Compare ALL times on the SAME set of days having all 12 observations.
    Incomplete days are excluded as whole days and reported, never filled or
    replaced by older days. Average close / daily 09:30 close equally by day.
    A single complete day produces an estimate; sample_valid separately gates
    min_valid_days (default 5 is a configurable policy, not statistical proof).
    Zero comparable days returns peak_time=None and empty means. Invalid data,
    DB errors, stale-reference checks and deadlines still raise, never fall back.
    Supply up to 20 dates. analyze_peak_time obtains observed target dates;
    an external calendar can instead detect entirely missing trading dates.
    Staleness uses calendar days since the last USED valid date, not the last
    stored date. No valid dates means unknown age (None), not stale history;
    no_comparable_days/sample_valid=False report that unusable sample.
    Staleness is never a reason to discard otherwise valid historical estimates.
    Valid extended-hours timestamps outside 09:00..15:30 are ignored before
    duplicate/price checks. Malformed timestamps still fail explicitly.
    """
    code = _code(code)
    today = _aware(datetime.now(KST) if as_of is None else as_of).date()
    _positive_limit(min_valid_days, "min_valid_days")
    _positive_limit(stale_after_days, "stale_after_days")
    if min_valid_days > 20:
        raise ValueError("min_valid_days cannot exceed 20")
    days = list(completed_trading_days)
    if (len(days) > 20 or any(type(day) is not date for day in days)
            or any(left >= right for left, right in zip(days, days[1:]))
            or any(day >= today for day in days)):
        raise ValueError("Supply at most 20 ascending distinct completed trading dates")
    samples = {day: {} for day in days}
    seen = set()
    rows = source.get_minute_bars(code, days[0], days[-1]) if len(days) > 0 else ()
    for bar in rows:
        day = _db_date(bar.trade_date)
        if day >= today or day < days[0] or day > days[-1]:
            continue
        at = _db_time(bar.trade_time)
        if not time(9) <= at <= time(15, 30):
            continue
        if day not in samples:
            raise PeakTimeError(f"{code} bar outside supplied trading calendar: {day}")
        if (day, at) in seen:
            raise PeakTimeError(f"{code} duplicate minute bar: {day} {at}")
        seen.add((day, at))
        opening, high, low, close = (
            _integer(value, name) for value, name in
            zip((bar.open, bar.high, bar.low, bar.close), ("open", "high", "low", "close"))
        )
        if min(opening, high, low, close) <= 0 or not (
            low <= min(opening, close) <= max(opening, close) <= high
        ):
            raise PeakTimeError(f"{code} invalid OHLC: {day} {at}")
        if _integer(bar.volume, "volume") < 0:
            raise PeakTimeError(f"{code} negative volume: {day} {at}")
        if at in TARGET_TIMES:
            samples[day][at] = close
    excluded = tuple(
        ExcludedDay(day, tuple(at for at in TARGET_TIMES if at not in samples[day]))
        for day in days if len(samples[day]) != len(TARGET_TIMES)
    )
    valid_days = tuple(day for day in days if len(samples[day]) == len(TARGET_TIMES))
    reasons = []
    if len(days) < 20:
        reasons.append(f"reference_history_short: {len(days)}/20 dates available")
    if valid_days and (today - valid_days[-1]).days > stale_after_days:
        reasons.append(
            f"stale_history: last_valid_date={valid_days[-1]}, "
            f"age={(today - valid_days[-1]).days} calendar days, threshold={stale_after_days}"
        )
    for item in excluded:
        reasons.append(
            f"incomplete_session {item.trade_date}: missing "
            + ", ".join(at.strftime("%H:%M") for at in item.missing_times)
        )
    if len(valid_days) < min_valid_days:
        reasons.append(f"insufficient_sample: {len(valid_days)}/{min_valid_days} valid days")
    if not valid_days:
        reasons.append("no_comparable_days: all 12 times including 09:30 are required")
    ratios = tuple(
        (at, math.fsum(samples[day][at] / samples[day][time(9, 30)]
                       for day in valid_days) / len(valid_days))
        for at in TARGET_TIMES
    ) if valid_days else ()
    if any(not math.isfinite(ratio) or ratio <= 0 for _, ratio in ratios):
        raise PeakTimeError(f"{code} invalid normalized price ratio")
    return PeakTimeResult(code, today, tuple(days),
                          max(ratios, key=lambda item: item[1])[0] if ratios else None,
                          ratios, valid_days, excluded, min_valid_days, tuple(reasons),
                          stale_after_days)


def analyze_peak_time(
    code: str, *, source: DatabaseMinuteSource,
    as_of: Optional[datetime] = None, market_open: Optional[datetime] = None,
    min_valid_days: int = 5, stale_after_days: int = 7,
) -> PeakTimeResult:
    """Single-stock read-only API, allowing caller-side per-stock error isolation.

    Read the target's latest <=20 observed minute dates before Korean today,
    then compare the same 12 times on complete days only. Old records remain
    usable and carry explicit age/shortage metadata. No reference stock,
    collection, persistence or automatic fallback. Entirely absent exchange
    dates cannot be detected from observed history; date_selection states this.
    With market_open, require a source deadline <= open and pre-open completion.
    """
    code = _code(code)
    _positive_limit(min_valid_days, "min_valid_days")
    _positive_limit(stale_after_days, "stale_after_days")
    if min_valid_days > 20:
        raise ValueError("min_valid_days cannot exceed 20")
    started = _aware(source.now() if as_of is None else as_of)
    if market_open is not None:
        opening = _aware(market_open)
        if source.deadline is None or source.deadline > opening:
            raise ValueError("Source requires a deadline no later than market_open")
        ensure_before_market_open(opening, now=source.now())
        if started.date() != opening.date():
            raise ValueError("as_of must match the market_open session")
    source.check_deadline()
    days = source.get_available_minute_days(code, as_of=started)
    result = select_peak_time(
        code, days, source=source, as_of=started,
        min_valid_days=min_valid_days, stale_after_days=stale_after_days,
    )
    reasons = tuple(
        reason.replace("reference_history_short:", "stored_history_short:", 1)
        for reason in result.incomplete_reasons
    )
    source.check_deadline()
    if market_open is not None:
        ensure_before_market_open(market_open, now=source.now())
    return replace(result, incomplete_reasons=reasons,
                   date_selection="target_stored_minute_dates")


def prepare_peak_times(
    codes: Sequence[str], reference_code: Optional[str] = None, *,
    market_open: datetime, source: DatabaseMinuteSource,
    expected_last_session: Optional[date] = None,
    min_valid_days: int = 5,
    stale_after_days: int = 7,
) -> Tuple[PeakTimeResult, ...]:
    """DB-only pre-open batch with explicit per-stock sample-quality results.

    Default: two minute-table SELECTs per target via analyze_peak_time.
    Explicit reference_code: one daily SELECT plus one minute SELECT per target.
    Inject a source whose
    deadline is <= actual exchange open, possibly with an earlier safety margin.
    Results use six-digit DB codes. Caller owns connection/transaction lifetime.
    Short history does not abort other stocks. Operational/data corruption
    errors still abort the batch; no partial success or previous-result fallback.
    """
    normalized = tuple(_code(code) for code in codes)
    reference_code = None if reference_code is None else _code(reference_code)
    _positive_limit(min_valid_days, "min_valid_days")
    _positive_limit(stale_after_days, "stale_after_days")
    if min_valid_days > 20:
        raise ValueError("min_valid_days cannot exceed 20")
    if not normalized or len(set(normalized)) != len(normalized):
        raise ValueError("codes must be nonempty and distinct")
    opening = _aware(market_open)
    if source.deadline is None or source.deadline > opening:
        raise ValueError("Source requires a deadline no later than market_open")
    started = _aware(source.now())
    ensure_before_market_open(opening, now=started)
    source.check_deadline()
    if reference_code is None:
        if expected_last_session is not None:
            raise ValueError("expected_last_session requires reference_code")
        results = tuple(analyze_peak_time(
            code, source=source, as_of=started, market_open=opening,
            min_valid_days=min_valid_days, stale_after_days=stale_after_days,
        ) for code in normalized)
        source.check_deadline()
        ensure_before_market_open(opening, now=source.now())
        return results
    days = source.get_completed_trading_days(
        reference_code, as_of=started, expected_last_session=expected_last_session,
    )
    results = tuple(select_peak_time(code, days, source=source, as_of=started,
                                    min_valid_days=min_valid_days,
                                    stale_after_days=stale_after_days)
                    for code in normalized)
    source.check_deadline()
    ensure_before_market_open(opening, now=source.now())
    return results
