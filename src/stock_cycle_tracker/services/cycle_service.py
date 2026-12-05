"""Cycle application service orchestrating repository, market provider, and cycle engine."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, timedelta
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

from stock_cycle_tracker.domain.engine import CycleEngine
from stock_cycle_tracker.domain.models import (
    Cycle,
    CycleAnalysis,
    ExchangePreference,
    Stock,
)
from stock_cycle_tracker.providers.base import MarketDataProvider
from stock_cycle_tracker.providers.cached_provider import CachedMarketDataProvider
from stock_cycle_tracker.storage.repository import StockCycleRepository

logger = logging.getLogger(__name__)


def sanitize_stock_query(query: str) -> str:
    if not query:
        return ""
    q = query.strip()
    q = re.sub(r"[\'\"`,;:]", "", q)
    q = re.sub(r"^(NSE|BSE|BOM|INDEX|EQUITY)\s*[:\-\s]\s*", "", q, flags=re.IGNORECASE)
    q = re.sub(r"\.(NS|BO|BSE|NSE)$", "", q, flags=re.IGNORECASE)
    q = re.sub(r"\-EQ$", "", q, flags=re.IGNORECASE)
    return q.strip()


def search_indian_stock_online(query: str) -> Optional[Tuple[str, str, ExchangePreference]]:
    clean_q = sanitize_stock_query(query)
    if not clean_q:
        return None

    try:
        url = f"https://query2.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(clean_q)}&quotesCount=6&newsCount=0"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode())
            quotes = data.get("quotes", [])
            for item in quotes:
                sym = item.get("symbol", "")
                if sym.endswith(".NS"):
                    clean_sym = sym[:-3]
                    name = item.get("shortname") or item.get("longname") or clean_sym
                    return clean_sym, name, ExchangePreference.NSE
                elif sym.endswith(".BO"):
                    clean_sym = sym[:-3]
                    name = item.get("shortname") or item.get("longname") or clean_sym
                    return clean_sym, name, ExchangePreference.BSE
    except Exception as e:
        logger.debug(f"Online stock search failed for '{query}': {e}")

    return None


class CycleService:
    """
    Orchestrates repository, market data provider, and cycle calculation engine.
    Supports per-user isolation, watchlists, full cycle CRUD (add/edit/delete),
    incremental full-cycle OHLC caching, and parallel market data fetching.
    """

    def __init__(
        self,
        repository: StockCycleRepository,
        provider: MarketDataProvider,
        engine: Optional[CycleEngine] = None,
        max_workers: int = 8,
    ) -> None:
        self.repo = repository
        self.provider = provider if isinstance(provider, CachedMarketDataProvider) else CachedMarketDataProvider(provider)
        self.engine = engine or CycleEngine()
        self.max_workers = max_workers

    def sanitize_and_resolve_stock(self, query: str, company_name: str = "") -> Stock:
        clean_q = sanitize_stock_query(query)
        if not clean_q:
            raise ValueError("Please provide a non-empty stock ticker or company name.")

        resolved_stock = self.provider.resolve_stock(clean_q)
        if resolved_stock:
            if company_name.strip() and (
                not resolved_stock.company_name
                or resolved_stock.company_name.upper() == resolved_stock.symbol.upper()
            ):
                resolved_stock.company_name = company_name.strip()
            return resolved_stock

        search_res = search_indian_stock_online(clean_q)
        if search_res:
            sym, name, exch = search_res
            return Stock(
                symbol=sym,
                company_name=company_name.strip() or name,
                preferred_exchange=exch,
                nse_symbol=sym if exch == ExchangePreference.NSE else None,
                bse_code=sym if exch == ExchangePreference.BSE else None,
            )

        if re.match(r"^[A-Z0-9&\-]+$", clean_q.upper()):
            return Stock(
                symbol=clean_q.upper(),
                company_name=company_name.strip() or clean_q.upper(),
                preferred_exchange=ExchangePreference.NSE,
            )

        raise ValueError(
            f"Could not find a valid Indian stock for '{query}'. Please check the symbol (e.g. RELIANCE, TCS, INFY)."
        )

    def add_stock_cycle(
        self,
        query: str,
        reference_date: date,
        company_name: str = "",
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> Tuple[Stock, Cycle, CycleAnalysis]:
        if reference_date > date.today():
            raise ValueError(f"Research date ({reference_date.strftime('%d-%b-%Y')}) cannot be in the future.")
        if reference_date.year < 1990:
            raise ValueError(f"Research date ({reference_date.strftime('%d-%b-%Y')}) must be after 1990.")

        resolved_stock = self.sanitize_and_resolve_stock(query, company_name)
        stock = self.repo.create_or_get_stock(resolved_stock, user_id=user_id)
        cycle = self.repo.add_cycle(
            stock_id=stock.id,
            reference_date=reference_date,
            user_id=user_id,
            watchlist_id=watchlist_id,
        )

        analysis = self._compute_cycle_analysis(stock, cycle)
        self.repo.save_snapshot(analysis, cycle_id=cycle.id)
        return stock, cycle, analysis

    def update_cycle(
        self,
        cycle_id: int,
        new_reference_date: date,
        user_id: Optional[int] = None,
    ) -> Optional[Cycle]:
        if new_reference_date > date.today():
            raise ValueError(f"Research date ({new_reference_date.strftime('%d-%b-%Y')}) cannot be in the future.")
        if new_reference_date.year < 1990:
            raise ValueError(f"Research date ({new_reference_date.strftime('%d-%b-%Y')}) must be after 1990.")
        return self.repo.update_cycle_date(cycle_id, new_reference_date, user_id=user_id)

    def delete_cycle(self, cycle_id: int, user_id: Optional[int] = None) -> bool:
        return self.repo.delete_cycle(cycle_id, user_id=user_id)

    def delete_stock(
        self,
        stock_id: int,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> bool:
        return self.repo.delete_stock(stock_id, user_id=user_id, watchlist_id=watchlist_id)

    def list_all_stocks(self, user_id: Optional[int] = None) -> List[Stock]:
        return self.repo.list_stocks(user_id=user_id)

    def get_dashboard_analyses(
        self,
        as_of_date: Optional[date] = None,
        force_refresh: bool = False,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> List[CycleAnalysis]:
        if force_refresh and isinstance(self.provider, CachedMarketDataProvider):
            self.provider.clear_cache()

        stock_cycles = self.repo.list_all_cycles(user_id=user_id, watchlist_id=watchlist_id)
        if not stock_cycles:
            return []

        wl_names = {
            wl.id: wl.name for wl in self.repo.list_watchlists(user_id=user_id)
        }

        def _compute_one(idx: int, stock: Stock, cycle: Cycle) -> Tuple[int, Optional[CycleAnalysis]]:
            try:
                analysis = self._compute_cycle_analysis(stock, cycle, as_of_date=as_of_date)
                analysis = replace(
                    analysis,
                    watchlist_id=cycle.watchlist_id,
                    watchlist_name=wl_names.get(cycle.watchlist_id, "Watchlist 1"),
                )
                return idx, analysis
            except Exception as e:
                logger.error(f"Error computing analysis for {stock.symbol} cycle {cycle.cycle_number}: {e}")
                return idx, None

        results: List[Optional[CycleAnalysis]] = [None] * len(stock_cycles)

        if len(stock_cycles) > 1:
            workers = min(self.max_workers, len(stock_cycles))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(_compute_one, idx, stock, cycle)
                    for idx, (stock, cycle) in enumerate(stock_cycles)
                ]
                for fut in as_completed(futures):
                    idx, analysis = fut.result()
                    results[idx] = analysis
        else:
            _, results[0] = _compute_one(0, stock_cycles[0][0], stock_cycles[0][1])

        analyses = [a for a in results if a is not None]

        if force_refresh:
            for (stock, cycle), analysis in zip(stock_cycles, results):
                if analysis is not None:
                    try:
                        self.repo.save_snapshot(analysis, cycle_id=cycle.id)
                    except Exception:
                        pass

        return analyses

    def get_stock_detail(
        self,
        symbol: str,
        lookback_days: int = 365,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        sym = symbol.strip().upper()
        stock = self.repo.get_stock(sym, user_id=user_id)
        if not stock:
            stock = self.provider.resolve_stock(sym)
            if not stock:
                return {}

        cycles = (
            self.repo.list_cycles_for_stock(stock.id, watchlist_id=watchlist_id)
            if stock.id
            else []
        )
        analyses: List[CycleAnalysis] = []
        for c in cycles:
            try:
                analyses.append(self._compute_cycle_analysis(stock, c))
            except Exception as e:
                logger.error(f"Error computing cycle {c.cycle_number} for detail view: {e}")

        end_date = date.today()
        start_date = end_date - timedelta(days=lookback_days)
        ohlc = list(self.repo.get_cached_ohlc(stock.symbol, start_date, end_date))

        needs_provider_fetch = False
        if not ohlc:
            needs_provider_fetch = True
        else:
            earliest_cached = ohlc[0].date
            if earliest_cached > start_date + timedelta(days=15):
                needs_provider_fetch = True
            else:
                expected_min_bars = max(5, int(lookback_days * 0.40))
                if len(ohlc) < expected_min_bars:
                    needs_provider_fetch = True

        if needs_provider_fetch:
            new_bars = list(self.provider.get_historical_ohlc(stock, start_date, end_date))
            if new_bars:
                self.repo.save_cached_ohlc(stock.symbol, new_bars)
                ohlc = list(self.repo.get_cached_ohlc(stock.symbol, start_date, end_date)) or new_bars

        ohlc = [b for b in ohlc if start_date <= b.date <= end_date]
        current_price, price_type, market_status = self.provider.get_current_price(stock)

        return {
            "stock": stock,
            "cycles": cycles,
            "analyses": analyses,
            "ohlc": ohlc,
            "current_price": current_price,
            "price_type": price_type,
            "market_status": market_status,
        }

    def _compute_cycle_analysis(
        self,
        stock: Stock,
        cycle: Cycle,
        as_of_date: Optional[date] = None,
    ) -> CycleAnalysis:
        calc_date = as_of_date or date.today()
        active_year = self.engine.determine_active_cycle_year(cycle.reference_date, calc_date)
        recurring_ref_date, _ = self.engine.calculate_cycle_boundaries(cycle.reference_date, active_year)

        fetch_start = recurring_ref_date - timedelta(days=5)
        fetch_end = calc_date + timedelta(days=1)

        ohlc = list(self.repo.get_cached_ohlc(stock.symbol, fetch_start, fetch_end))
        has_ref_bars = any(
            recurring_ref_date <= b.date <= recurring_ref_date + timedelta(days=15)
            for b in ohlc
        )

        span_days = max(0, (calc_date - recurring_ref_date).days)
        expected_min_bars = max(1, int(span_days * 0.45)) if span_days >= 10 else 1

        if not has_ref_bars or len(ohlc) < expected_min_bars:
            full_bars = list(self.provider.get_historical_ohlc(stock, fetch_start, fetch_end))
            if full_bars:
                self.repo.save_cached_ohlc(stock.symbol, full_bars)
                ohlc = list(self.repo.get_cached_ohlc(stock.symbol, fetch_start, fetch_end)) or full_bars
        elif ohlc:
            latest_cached = ohlc[-1].date
            if latest_cached < calc_date - timedelta(days=3):
                tail_bars = list(
                    self.provider.get_historical_ohlc(
                        stock,
                        latest_cached + timedelta(days=1),
                        fetch_end,
                    )
                )
                if tail_bars:
                    self.repo.save_cached_ohlc(stock.symbol, tail_bars)
                    ohlc = list(self.repo.get_cached_ohlc(stock.symbol, fetch_start, fetch_end))

        current_price, price_type, _ = self.provider.get_current_price(stock)

        return self.engine.compute_analysis(
            stock=stock,
            cycle=cycle,
            historical_ohlc=ohlc,
            current_price=current_price,
            price_type=price_type,
            as_of_date=calc_date,
            data_source=self.provider.provider_name,
        )
