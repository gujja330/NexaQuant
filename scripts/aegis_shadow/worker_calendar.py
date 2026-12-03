"""Supply the reviewed market schedule to shared engines in private workers."""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from scripts.aegis_shadow.calendar import ExchangeCalendar


def install(record):
    from backend.research.evidence import trading_calendars as shared

    market = record["market"]
    start, end = (date.fromisoformat(record[key]) for key in ("start", "end"))
    closes = {date.fromisoformat(day): time.fromisoformat(close) for day, close in record["closes"].items()}
    calendar = ExchangeCalendar(ZoneInfo(record["timezone"]), start, end, closes)
    original = shared.is_trading_day

    def trading_day(day, scope):
        return day in closes if scope.lower() == market and start <= day <= end else original(day, scope)

    shared.is_trading_day = trading_day
    if market == "usa":
        def completed(now, *, through=None):
            latest = calendar.completed(now)
            if through is None or latest <= through:
                return latest
            return max(day for day in closes if day <= through)

        shared.completed_nyse_session = completed
    else:
        from scripts import check_data_freshness

        days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
        old = check_data_freshness.NSE_HOLIDAYS_2026
        check_data_freshness.NSE_HOLIDAYS_2026 = {day for day in old if not start <= day <= end} | {
            day for day in days if day.weekday() < 5 and day not in closes}
        check_data_freshness.completed_nse_session = lambda now=None: calendar.completed(now or datetime.now(timezone.utc))


def main():
    from scripts import check_data_freshness

    check_data_freshness.main()


if __name__ == "__main__":
    main()
