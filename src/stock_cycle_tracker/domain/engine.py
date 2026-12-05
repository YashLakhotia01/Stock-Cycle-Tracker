"""Core Cycle Calculation Engine."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional, Sequence

from stock_cycle_tracker.domain.buckets import BucketClassifier
from stock_cycle_tracker.domain.calendar import TradingCalendar
from stock_cycle_tracker.domain.models import (
    Cycle,
    CycleAnalysis,
    CycleStatus,
    NormalizedOHLC,
    PriceType,
    Stock,
    utc_now,
)


class CycleEngine:
    """
    Computes deterministic cycle analysis for a given stock and research date.
    Pure domain logic with zero network/UI dependencies.
    """

    def __init__(
        self,
        calendar: Optional[TradingCalendar] = None,
        bucket_classifier: Optional[BucketClassifier] = None,
    ) -> None:
        self.calendar = calendar or TradingCalendar()
        self.bucket_classifier = bucket_classifier or BucketClassifier()

    def determine_active_cycle_year(
        self,
        original_ref_date: date,
        as_of_date: date,
    ) -> int:
        curr_year = as_of_date.year
        curr_annual_ref = self.calendar.resolve_annual_occurrence(original_ref_date, curr_year)
        if as_of_date < curr_annual_ref:
            return curr_year - 1
        return curr_year

    def calculate_cycle_boundaries(
        self,
        original_ref_date: date,
        cycle_year: int,
    ) -> tuple[date, date]:
        start_date = self.calendar.resolve_annual_occurrence(original_ref_date, cycle_year)
        next_cycle_start = self.calendar.resolve_annual_occurrence(original_ref_date, cycle_year + 1)
        end_date = next_cycle_start - timedelta(days=1)
        return start_date, end_date

    @staticmethod
    def compute_last_ref_high_touch(
        sorted_bars: Sequence[NormalizedOHLC],
        actual_trading_date: date,
        ref_high: float,
        current_price: float,
        calc_date: date,
        has_ref_bar: bool,
    ) -> tuple[Optional[date], Optional[int], bool]:
        """
        Finds the most recent date after `actual_trading_date` (up to `calc_date`)
        on which the stock touched `ref_high` via:
          1. Intraday trading range: low <= ref_high <= high
          2. Gap-up cross:           prev_close < ref_high and high >= ref_high
          3. Gap-down cross:         prev_close > ref_high and low <= ref_high

        Returns (last_touched_date, calendar_days_since_touch, retested_after_ld).
        - If never retested after the LD date, anchors to `actual_trading_date`
          with `retested_after_ld=False`.
        - If reference OHLC data is missing altogether, returns (None, None, False).
        """
        if not has_ref_bar or ref_high <= 0:
            return None, None, False

        cycle_bars = [
            b for b in sorted_bars
            if actual_trading_date <= b.date <= calc_date
        ]

        last_retest_date: Optional[date] = None
        prev_close: Optional[float] = None

        for bar in cycle_bars:
            if bar.date == actual_trading_date:
                prev_close = float(bar.close)
                continue

            low = float(bar.low)
            high = float(bar.high)

            intraday_touch = low <= ref_high <= high
            gap_up_touch = prev_close is not None and prev_close < ref_high and high >= ref_high
            gap_down_touch = prev_close is not None and prev_close > ref_high and low <= ref_high

            if intraday_touch or gap_up_touch or gap_down_touch:
                last_retest_date = bar.date

            prev_close = float(bar.close)

        if (
            current_price > 0
            and prev_close is not None
            and cycle_bars
            and cycle_bars[-1].date < calc_date
            and calc_date > actual_trading_date
        ):
            live_exact = abs(current_price - ref_high) <= 1e-6
            live_gap_up = prev_close < ref_high <= current_price
            live_gap_down = prev_close > ref_high >= current_price
            if live_exact or live_gap_up or live_gap_down:
                last_retest_date = calc_date

        if last_retest_date is not None:
            days_diff = max(0, (calc_date - last_retest_date).days)
            return last_retest_date, days_diff, True

        days_from_ld = max(0, (calc_date - actual_trading_date).days)
        return actual_trading_date, days_from_ld, False

    def compute_analysis(
        self,
        stock: Stock,
        cycle: Cycle,
        historical_ohlc: Sequence[NormalizedOHLC],
        current_price: float,
        price_type: PriceType = PriceType.CLOSE,
        as_of_date: Optional[date] = None,
        data_source: str = "NSE",
        is_fallback_or_stale: bool = False,
    ) -> CycleAnalysis:
        calc_date = as_of_date or date.today()
        cycle_year = self.determine_active_cycle_year(cycle.reference_date, calc_date)
        recurring_ref_date, cycle_end_date = self.calculate_cycle_boundaries(
            cycle.reference_date, cycle_year
        )

        sorted_bars = sorted(historical_ohlc, key=lambda b: b.date)
        ohlc_by_date = {bar.date: bar for bar in sorted_bars}
        known_dates = sorted(ohlc_by_date.keys())

        actual_trading_date = self.calendar.resolve_next_trading_day(
            recurring_ref_date, known_trading_days=known_dates
        )

        ref_bar = ohlc_by_date.get(actual_trading_date)
        if ref_bar is not None:
            ref_high = float(ref_bar.high)
            ref_low = float(ref_bar.low)
        else:
            ref_high = current_price
            ref_low = current_price

        if ref_high > 0:
            percentage_change = ((current_price - ref_high) / ref_high) * 100.0
        else:
            percentage_change = 0.0

        bucket = self.bucket_classifier.classify(percentage_change)

        last_touch_date, days_since_touch, retested = self.compute_last_ref_high_touch(
            sorted_bars=sorted_bars,
            actual_trading_date=actual_trading_date,
            ref_high=ref_high,
            current_price=current_price,
            calc_date=calc_date,
            has_ref_bar=ref_bar is not None,
        )

        if calc_date < recurring_ref_date:
            cycle_status = CycleStatus.UPCOMING
        elif calc_date > cycle_end_date:
            cycle_status = CycleStatus.COMPLETED
        else:
            cycle_status = CycleStatus.ACTIVE

        return CycleAnalysis(
            stock_symbol=stock.symbol,
            company_name=stock.company_name or stock.symbol,
            cycle_number=cycle.cycle_number,
            original_reference_date=cycle.reference_date,
            recurring_reference_date=recurring_ref_date,
            actual_reference_trading_date=actual_trading_date,
            exchange=stock.preferred_exchange.value,
            reference_high=round(ref_high, 2),
            reference_low=round(ref_low, 2),
            current_price=round(current_price, 2),
            price_type=price_type,
            calculation_date=calc_date,
            percentage_change=round(percentage_change, 2),
            bucket=bucket,
            cycle_start_date=recurring_ref_date,
            cycle_end_date=cycle_end_date,
            data_source=data_source,
            last_data_refresh=utc_now(),
            is_fallback_or_stale=is_fallback_or_stale,
            cycle_status=cycle_status,
            last_touched_ref_high_date=last_touch_date,
            days_since_ref_high_touch=days_since_touch,
            ref_high_retested=retested,
        )
