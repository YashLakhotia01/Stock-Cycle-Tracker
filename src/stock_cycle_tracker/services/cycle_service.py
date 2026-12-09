"""Cycle application service orchestrating repository, market provider, and cycle engine.

Designed to scale cleanly from 5 stocks to 2,500+ NSE/BSE stocks without dashboard timeouts:
- Small watchlists (<= 25 cycles): compute synchronously in parallel (<5s).
- Large watchlists (> 25 cycles): return persisted snapshots in ONE fast SQL query (<1s)
  and run a rate-limit-safe background batch sync (`yf.download` in chunks of 40 tickers)
  that continuously updates `latest_cycle_analyses` in PostgreSQL.
- Automatically resolves 6-digit numeric BSE codes (e.g., 541729 -> HDFCAMC.NS) and
  plain-name IPOs via company name lookup and caches the resolved ticker in Neon.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import logging
import re
import threading
import statistics
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.parse
import urllib.request

from stock_cycle_tracker.domain.engine import CycleEngine
from stock_cycle_tracker.domain.models import (
    Cycle,
    CycleAnalysis,
    CycleStatus,
    ExchangePreference,
    MarketSessionStatus,
    NormalizedOHLC,
    PriceType,
    Stock,
    utc_now,
)
from stock_cycle_tracker.providers.base import MarketDataProvider
from stock_cycle_tracker.providers.cached_provider import CachedMarketDataProvider
from stock_cycle_tracker.providers.session import MarketSessionInspector
from stock_cycle_tracker.storage.repository import StockCycleRepository

logger = logging.getLogger(__name__)


def sanitize_stock_query(query: str) -> str:
    if not query:
        return ""
    q = query.strip()
    q = re.sub(r"['\"`,;:]", "", q)
    q = re.sub(r"^(XNSE|XBOM|NSE|BSE|BOM|INDEX|EQUITY)\s*[:\-\s]\s*", "", q, flags=re.IGNORECASE)
    q = re.sub(r"\.(NS|BO|BSE|NSE)$", "", q, flags=re.IGNORECASE)
    q = re.sub(r"\-EQ$", "", q, flags=re.IGNORECASE)
    return q.strip()


def _clean_company_name_for_search(name: str) -> str:
    """Strips boilerplate legal suffixes so Yahoo Finance Search finds the Indian equity reliably."""
    cleaned = re.sub(r"\([^)]*\)", " ", name or "")
    cleaned = re.sub(
        r"\b(LIMITED|LTD|PRIVATE|PVT|INDIA|CORPORATION|CORP|COMPANY|CO|ENTERPRISES|INC|PLC|INVIT)\b\.?",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[^A-Za-z0-9&\s\-]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or (name or "").strip()


def search_indian_stock_online(query: str) -> Optional[Tuple[str, str, ExchangePreference]]:
    clean_q = sanitize_stock_query(query)
    if not clean_q:
        return None

    queries_to_try = [clean_q]
    short_q = _clean_company_name_for_search(clean_q)
    if short_q and short_q.lower() != clean_q.lower():
        queries_to_try.append(short_q)

    for candidate in queries_to_try:
        try:
            url = (
                "https://query2.finance.yahoo.com/v1/finance/search"
                f"?q={urllib.parse.quote(candidate)}&quotesCount=8&newsCount=0"
            )
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode())
                quotes = data.get("quotes", [])
                # Prefer NSE (.NS) alphabetic symbol first — far more reliable on yfinance
                for item in quotes:
                    sym = str(item.get("symbol", ""))
                    if sym.endswith(".NS") and not sym[:-3].isdigit():
                        clean_sym = sym[:-3]
                        name = item.get("shortname") or item.get("longname") or clean_sym
                        return clean_sym, name, ExchangePreference.NSE
                # Fallback to alphabetic BSE (.BO) symbol
                for item in quotes:
                    sym = str(item.get("symbol", ""))
                    if sym.endswith(".BO") and not sym[:-3].isdigit():
                        clean_sym = sym[:-3]
                        name = item.get("shortname") or item.get("longname") or clean_sym
                        return clean_sym, name, ExchangePreference.BSE
        except Exception as e:
            logger.debug(f"Online stock search failed for '{candidate}': {e}")

    return None


def _yahoo_ticker_for_stock(stock: Stock) -> Optional[str]:
    """
    Returns a Yahoo Finance ticker ONLY when we already have an alphabetic symbol.
    Yahoo Finance returns empty data for 6-digit numeric BSE codes (e.g. 541729.BO),
    so numeric-only symbols return None here to trigger automatic company-name resolution.
    """
    if stock.nse_symbol:
        nse = stock.nse_symbol.strip().upper()
        if nse and " " not in nse and not nse.isdigit():
            return f"{nse}.NS"

    if stock.bse_code:
        bse = stock.bse_code.strip().upper()
        if bse and " " not in bse and not bse.isdigit():
            return f"{bse}.BO"

    sym = stock.symbol.strip().upper()
    if not sym or " " in sym or sym.isdigit():
        return None

    if stock.preferred_exchange == ExchangePreference.BSE:
        return f"{sym}.BO"
    return f"{sym}.NS"


class CycleService:
    """Orchestrates repository, market data provider, cycle engine, and background batch sync."""

    SYNC_INLINE_THRESHOLD = 25   # Watchlists larger than this return snapshots instantly + sync in background
    BATCH_CHUNK_SIZE = 40        # Safe chunk size to avoid Yahoo Finance 429 rate limits
    SNAPSHOT_MAX_AGE_LIVE = 900      # 15 min during market hours
    SNAPSHOT_MAX_AGE_CLOSED = 21600  # 6 hours when market is closed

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
        self.session_inspector = MarketSessionInspector()
        self._sync_lock = threading.Lock()
        self._active_sync_keys: set[Tuple[Optional[int], Optional[int]]] = set()
        self._valuation_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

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

        search_target = company_name.strip() if (clean_q.isdigit() and company_name.strip()) else clean_q
        search_res = search_indian_stock_online(search_target)
        if search_res:
            sym, name, exch = search_res
            return Stock(
                symbol=sym,
                company_name=company_name.strip() or name,
                preferred_exchange=exch,
                nse_symbol=sym if exch == ExchangePreference.NSE else None,
                bse_code=clean_q if clean_q.isdigit() else (sym if exch == ExchangePreference.BSE else None),
            )

        if re.match(r"^[A-Z0-9&\-]+$", clean_q.upper()):
            exch = ExchangePreference.BSE if clean_q.isdigit() else ExchangePreference.NSE
            return Stock(
                symbol=clean_q.upper(),
                company_name=company_name.strip() or clean_q.upper(),
                preferred_exchange=exch,
                nse_symbol=clean_q.upper() if exch == ExchangePreference.NSE else None,
                bse_code=clean_q.upper() if exch == ExchangePreference.BSE else None,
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
        if cycle.id is not None:
            self.repo.upsert_latest_analyses([(cycle.id, analysis)])
        return stock, cycle, analysis

    def update_cycle(
        self,
        cycle_id: int,
        new_reference_date: date,
        user_id: Optional[int] = None,
    ) -> Optional[Cycle]:
        updated, _ = self.update_cycle_and_analyze(
            cycle_id=cycle_id,
            new_reference_date=new_reference_date,
            user_id=user_id,
        )
        return updated

    def update_cycle_and_analyze(
        self,
        cycle_id: int,
        new_reference_date: date,
        user_id: Optional[int] = None,
    ) -> Tuple[Optional[Cycle], Optional[CycleAnalysis]]:
        """Updates a cycle's reference date and immediately recomputes its snapshot."""
        if new_reference_date > date.today():
            raise ValueError(f"Research date ({new_reference_date.strftime('%d-%b-%Y')}) cannot be in the future.")
        if new_reference_date.year < 1990:
            raise ValueError(f"Research date ({new_reference_date.strftime('%d-%b-%Y')}) must be after 1990.")

        updated = self.repo.update_cycle_date(cycle_id, new_reference_date, user_id=user_id)
        if updated is None:
            return None, None

        analysis: Optional[CycleAnalysis] = None
        pair = self.repo.get_cycle_with_stock(cycle_id, user_id=user_id)
        if pair is not None:
            stock, cycle, wl_name = pair
            try:
                # If numeric BSE code isn't resolved yet, resolve once so chart/edit gets live prices
                if _yahoo_ticker_for_stock(stock) is None:
                    q = stock.company_name.strip() or stock.symbol
                    found = search_indian_stock_online(q)
                    if found and stock.id is not None:
                        sym, _, exch = found
                        if exch == ExchangePreference.NSE:
                            stock.nse_symbol = sym
                            stock.preferred_exchange = ExchangePreference.NSE
                            self.repo.update_stock_resolved_tickers([(stock.id, sym, None, "NSE")])
                        else:
                            stock.bse_code = sym
                            stock.preferred_exchange = ExchangePreference.BSE
                            self.repo.update_stock_resolved_tickers([(stock.id, None, sym, "BSE")])

                computed = self._compute_cycle_analysis(stock, cycle)
                analysis = replace(
                    computed,
                    cycle_id=cycle.id,
                    watchlist_id=cycle.watchlist_id,
                    watchlist_name=wl_name,
                )
                if cycle.id is not None:
                    self.repo.upsert_latest_analyses([(cycle.id, analysis)])
            except Exception as e:
                logger.warning(f"Immediate recompute after edit failed for cycle {cycle_id}: {e}")
        return updated, analysis

    def delete_cycle(self, cycle_id: int, user_id: Optional[int] = None) -> bool:
        return self.repo.delete_cycle(cycle_id, user_id=user_id)

    def bulk_delete_cycles(self, cycle_ids: Sequence[int], user_id: Optional[int] = None) -> int:
        return self.repo.bulk_delete_cycles(cycle_ids, user_id=user_id)

    def clear_watchlist(self, watchlist_id: Optional[int], user_id: Optional[int] = None) -> int:
        return self.repo.clear_watchlist_cycles(watchlist_id, user_id=user_id)

    def delete_stock(
        self,
        stock_id: int,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> bool:
        return self.repo.delete_stock(stock_id, user_id=user_id, watchlist_id=watchlist_id)

    def list_all_stocks(self, user_id: Optional[int] = None) -> List[Stock]:
        return self.repo.list_stocks(user_id=user_id)

    def _build_placeholder_analysis(
        self,
        stock: Stock,
        cycle: Cycle,
        calc_date: date,
        watchlist_name: str = "Watchlist 1",
        bucket_label: str = "Syncing...",
        data_source: str = "PENDING",
    ) -> CycleAnalysis:
        active_year = self.engine.determine_active_cycle_year(cycle.reference_date, calc_date)
        recurring_ref_date, cycle_end_date = self.engine.calculate_cycle_boundaries(
            cycle.reference_date, active_year
        )
        actual_date = self.engine.calendar.resolve_next_trading_day(recurring_ref_date)
        return CycleAnalysis(
            stock_symbol=stock.symbol,
            company_name=stock.company_name or stock.symbol,
            cycle_number=cycle.cycle_number,
            original_reference_date=cycle.reference_date,
            recurring_reference_date=recurring_ref_date,
            actual_reference_trading_date=actual_date,
            exchange=stock.preferred_exchange.value,
            reference_high=0.0,
            reference_low=0.0,
            current_price=0.0,
            price_type=PriceType.CLOSE,
            calculation_date=calc_date,
            percentage_change=0.0,
            bucket=bucket_label,
            cycle_start_date=recurring_ref_date,
            cycle_end_date=cycle_end_date,
            data_source=data_source,
            last_data_refresh=utc_now(),
            is_fallback_or_stale=True,
            cycle_status=CycleStatus.ACTIVE,
            cycle_id=cycle.id,
            watchlist_id=cycle.watchlist_id,
            watchlist_name=watchlist_name,
            last_touched_ref_high_date=None,
            days_since_ref_high_touch=None,
            ref_high_retested=False,
        )

    def _snapshot_is_fresh(self, updated_at: Optional[datetime], calc_date: date) -> bool:
        if updated_at is None:
            return False
        now = datetime.now(timezone.utc)
        ts = updated_at if updated_at.tzinfo is not None else updated_at.replace(tzinfo=timezone.utc)
        age_sec = (now - ts).total_seconds()
        is_open = self.session_inspector.is_market_open()
        max_age = self.SNAPSHOT_MAX_AGE_LIVE if is_open else self.SNAPSHOT_MAX_AGE_CLOSED
        return age_sec < max_age and ts.date() >= calc_date - timedelta(days=1)

    def get_dashboard_analyses(
        self,
        as_of_date: Optional[date] = None,
        force_refresh: bool = False,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> List[CycleAnalysis]:
        calc_date = as_of_date or date.today()
        rows = self.repo.list_cycles_with_latest_analyses(
            user_id=user_id, watchlist_id=watchlist_id
        )
        if not rows:
            return []

        # Large watchlist (> 25 cycles, e.g. 2,146 stocks):
        # Return persisted snapshots immediately (< 1s) and sync unsynced/stale rows in background.
        if len(rows) > self.SYNC_INLINE_THRESHOLD:
            wl_names = {w.id: w.name for w in self.repo.list_watchlists(user_id=user_id)}
            analyses: List[CycleAnalysis] = []
            missing_or_stale = 0

            for stock, cycle, cached_analysis, updated_at in rows:
                if cached_analysis is not None:
                    analyses.append(cached_analysis)
                    if not self._snapshot_is_fresh(updated_at, calc_date):
                        missing_or_stale += 1
                    elif cached_analysis.calculation_date.weekday() >= 5:
                        missing_or_stale += 1
                    elif cached_analysis.current_price <= 0 and cached_analysis.data_source != "NO_DATA":
                        missing_or_stale += 1
                else:
                    missing_or_stale += 1
                    analyses.append(
                        self._build_placeholder_analysis(
                            stock,
                            cycle,
                            calc_date,
                            watchlist_name=wl_names.get(cycle.watchlist_id, "Watchlist 1"),
                        )
                    )

            # Smart Refresh: if unsynced/stale rows remain, finish those FIRST without restarting fresh rows.
            # Only force-refresh already-fresh rows if the user explicitly clicks Refresh after everything is synced.
            if missing_or_stale > 0:
                self.trigger_background_sync(
                    user_id=user_id,
                    watchlist_id=watchlist_id,
                    force=False,
                )
            elif force_refresh:
                self.trigger_background_sync(
                    user_id=user_id,
                    watchlist_id=watchlist_id,
                    force=True,
                )
            return analyses

        # Small watchlist (<= 25 cycles): use fresh snapshots if available, or compute inline in parallel
        if not force_refresh and all(
            cached is not None and self._snapshot_is_fresh(upd, calc_date)
            for _, _, cached, upd in rows
        ):
            return [cached for _, _, cached, _ in rows if cached is not None]

        if force_refresh and isinstance(self.provider, CachedMarketDataProvider):
            self.provider.clear_cache()

        wl_names = {w.id: w.name for w in self.repo.list_watchlists(user_id=user_id)}

        def _compute_one(idx: int, stock: Stock, cycle: Cycle) -> Tuple[int, Optional[int], Optional[CycleAnalysis]]:
            try:
                analysis = self._compute_cycle_analysis(stock, cycle, as_of_date=calc_date)
                analysis = replace(
                    analysis,
                    watchlist_id=cycle.watchlist_id,
                    watchlist_name=wl_names.get(cycle.watchlist_id, "Watchlist 1"),
                )
                return idx, cycle.id, analysis
            except Exception as e:
                logger.error(f"Error computing analysis for {stock.symbol} cycle {cycle.cycle_number}: {e}")
                return idx, cycle.id, None

        results: List[Optional[CycleAnalysis]] = [None] * len(rows)
        to_persist: List[Tuple[int, CycleAnalysis]] = []

        if len(rows) > 1:
            workers = min(self.max_workers, len(rows))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(_compute_one, idx, stock, cycle)
                    for idx, (stock, cycle, _, _) in enumerate(rows)
                ]
                for fut in as_completed(futures):
                    idx, cid, analysis = fut.result()
                    results[idx] = analysis
                    if cid is not None and analysis is not None:
                        to_persist.append((cid, analysis))
        else:
            _, cid, analysis = _compute_one(0, rows[0][0], rows[0][1])
            results[0] = analysis
            if cid is not None and analysis is not None:
                to_persist.append((cid, analysis))

        if to_persist:
            try:
                self.repo.upsert_latest_analyses(to_persist)
            except Exception as e:
                logger.warning(f"Could not persist latest analyses: {e}")

        return [a for a in results if a is not None]

    # ------------------ Background Batch Sync for Large Watchlists ------------------

    def trigger_background_sync(
        self,
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
        force: bool = False,
    ) -> bool:
        """Starts a deduplicated background thread to batch-fetch prices safely."""
        key = (user_id, watchlist_id)
        with self._sync_lock:
            if key in self._active_sync_keys:
                return False
            self._active_sync_keys.add(key)

        thread = threading.Thread(
            target=self._run_background_sync,
            args=(user_id, watchlist_id, force, key),
            daemon=True,
            name=f"sct-sync-{user_id}-{watchlist_id}",
        )
        thread.start()
        return True

    def _run_background_sync(
        self,
        user_id: Optional[int],
        watchlist_id: Optional[int],
        force: bool,
        sync_key: Tuple[Optional[int], Optional[int]],
    ) -> None:
        try:
            calc_date = date.today()
            rows = self.repo.list_cycles_with_latest_analyses(
                user_id=user_id, watchlist_id=watchlist_id
            )
            if not rows:
                return

            pending: List[Tuple[Stock, Cycle]] = []
            for stock, cycle, cached, updated_at in rows:
                needs = (
                    force
                    or cached is None
                    or not self._snapshot_is_fresh(updated_at, calc_date)
                    or cached.calculation_date.weekday() >= 5
                    or (cached.current_price <= 0 and cached.data_source != "NO_DATA")
                )
                if needs:
                    pending.append((stock, cycle))

            if not pending:
                return

            # Group cycles by stock so multi-cycle stocks are only fetched ONCE
            by_stock: Dict[str, Tuple[Stock, List[Cycle]]] = {}
            for stock, cycle in pending:
                sym = stock.symbol.upper()
                if sym not in by_stock:
                    by_stock[sym] = (stock, [])
                by_stock[sym][1].append(cycle)

            # Prioritize already-known alphabetic NSE tickers first, then numeric BSE / IPO lookups
            stock_entries = sorted(
                by_stock.values(),
                key=lambda item: (0 if _yahoo_ticker_for_stock(item[0]) else 1, item[0].symbol),
            )

            total_stocks = len(stock_entries)
            total_batches = (total_stocks + self.BATCH_CHUNK_SIZE - 1) // self.BATCH_CHUNK_SIZE
            logger.info(
                "[Sync] Starting background batch sync: %d stocks (%d cycles) in %d batches",
                total_stocks,
                len(pending),
                total_batches,
            )

            is_open = self.session_inspector.is_market_open()
            price_type = PriceType.LIVE if is_open else PriceType.CLOSE
            fetch_start = calc_date - timedelta(days=385)
            fetch_end = calc_date + timedelta(days=1)

            total_updated = 0
            for batch_num, i in enumerate(range(0, total_stocks, self.BATCH_CHUNK_SIZE), start=1):
                chunk = stock_entries[i : i + self.BATCH_CHUNK_SIZE]
                try:
                    updated_in_batch = self._sync_chunk(
                        chunk, fetch_start, fetch_end, calc_date, price_type
                    )
                    total_updated += updated_in_batch
                    logger.info(
                        "[Sync] Batch %d/%d done — %d/%d stocks processed (%d cycles updated so far)",
                        batch_num,
                        total_batches,
                        min(i + len(chunk), total_stocks),
                        total_stocks,
                        total_updated,
                    )
                except Exception:
                    logger.exception("[Sync] Batch %d/%d failed", batch_num, total_batches)
                # Polite pause between Yahoo Finance batches to avoid 429 rate limits
                if i + self.BATCH_CHUNK_SIZE < total_stocks:
                    time.sleep(1.2)

            logger.info(
                "[Sync] Background sync completed: %d cycles updated across %d stocks",
                total_updated,
                total_stocks,
            )
        except Exception:
            logger.exception("[Sync] Background sync crashed")
        finally:
            with self._sync_lock:
                self._active_sync_keys.discard(sync_key)

    def _resolve_missing_tickers_parallel(
        self,
        unresolved: Sequence[Tuple[Stock, List[Cycle]]],
    ) -> Tuple[Dict[str, Tuple[Stock, List[Cycle]]], List[Tuple[int, Optional[str], Optional[str], str]]]:
        """Resolves numeric BSE codes (5xxxxx) & plain-name IPOs via Yahoo Search in parallel."""
        resolved_map: Dict[str, Tuple[Stock, List[Cycle]]] = {}
        db_updates: List[Tuple[int, Optional[str], Optional[str], str]] = []

        def _lookup_one(stock: Stock) -> Tuple[Stock, Optional[Tuple[str, str, ExchangePreference]]]:
            query = stock.company_name.strip() if stock.company_name and stock.company_name.strip() != stock.symbol else stock.symbol
            found = search_indian_stock_online(query)
            if not found and stock.symbol and not stock.symbol.isdigit() and query != stock.symbol:
                found = search_indian_stock_online(stock.symbol)
            return stock, found

        by_id = {id(stock): (stock, cycles) for stock, cycles in unresolved}
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(_lookup_one, stock) for stock, _ in unresolved]
            for fut in as_completed(futures):
                try:
                    stock, found = fut.result()
                    if not found:
                        continue
                    sym, _, exch = found
                    yf_sym = f"{sym}.BO" if exch == ExchangePreference.BSE else f"{sym}.NS"
                    resolved_map[yf_sym] = by_id[id(stock)]
                    if stock.id is not None:
                        if exch == ExchangePreference.NSE:
                            db_updates.append((stock.id, sym, None, ExchangePreference.NSE.value))
                        else:
                            db_updates.append((stock.id, None, sym, ExchangePreference.BSE.value))
                except Exception:
                    pass

        return resolved_map, db_updates

    def _sync_chunk(
        self,
        chunk: Sequence[Tuple[Stock, List[Cycle]]],
        fetch_start: date,
        fetch_end: date,
        calc_date: date,
        price_type: PriceType,
    ) -> int:
        import pandas as pd
        import yfinance as yf

        ticker_map: Dict[str, Tuple[Stock, List[Cycle]]] = {}
        unresolved: List[Tuple[Stock, List[Cycle]]] = []

        for stock, cycles in chunk:
            yf_sym = _yahoo_ticker_for_stock(stock)
            if yf_sym:
                ticker_map[yf_sym] = (stock, cycles)
            else:
                unresolved.append((stock, cycles))

        if unresolved:
            extra_map, db_updates = self._resolve_missing_tickers_parallel(unresolved)
            ticker_map.update(extra_map)
            if db_updates:
                try:
                    self.repo.update_stock_resolved_tickers(db_updates)
                except Exception as e:
                    logger.debug("Could not persist resolved tickers: %s", e)

        matched_cycle_ids: set[int] = set()
        to_upsert: List[Tuple[int, CycleAnalysis]] = []

        if ticker_map:
            tickers = list(ticker_map.keys())
            df = yf.download(
                tickers=tickers,
                start=fetch_start.isoformat(),
                end=fetch_end.isoformat(),
                interval="1d",
                group_by="ticker",
                auto_adjust=False,
                progress=False,
                threads=False,
            )

            single_ticker = len(tickers) == 1
            for yf_sym, (stock, cycles) in ticker_map.items():
                try:
                    if df is None or df.empty:
                        continue
                    if single_ticker:
                        sub = df
                        if isinstance(sub.columns, pd.MultiIndex):
                            sub = sub[yf_sym] if yf_sym in sub.columns.get_level_values(0) else sub.droplevel(0, axis=1)
                    else:
                        if not isinstance(df.columns, pd.MultiIndex) or yf_sym not in df.columns.get_level_values(0):
                            continue
                        sub = df[yf_sym]

                    sub = sub.dropna(subset=["High", "Low", "Close"], how="any")
                    if sub.empty:
                        continue

                    bars: List[NormalizedOHLC] = []
                    for ts, row in sub.iterrows():
                        bar_dt = ts.date() if hasattr(ts, "date") else date.fromisoformat(str(ts)[:10])
                        bars.append(
                            NormalizedOHLC(
                                date=bar_dt,
                                open=float(row["Open"]) if pd.notna(row["Open"]) else float(row["Close"]),
                                high=float(row["High"]),
                                low=float(row["Low"]),
                                close=float(row["Close"]),
                                volume=int(row["Volume"]) if "Volume" in row and pd.notna(row["Volume"]) else 0,
                                source="NSE" if yf_sym.endswith(".NS") else "BSE",
                            )
                        )

                    if not bars:
                        continue

                    current_price = float(bars[-1].close)
                    for cycle in cycles:
                        if cycle.id is None:
                            continue
                        analysis = self.engine.compute_analysis(
                            stock=stock,
                            cycle=cycle,
                            historical_ohlc=bars,
                            current_price=current_price,
                            price_type=price_type,
                            as_of_date=calc_date,
                            data_source="YahooFinanceBatch",
                        )
                        to_upsert.append((cycle.id, analysis))
                        matched_cycle_ids.add(cycle.id)
                except Exception as e:
                    logger.debug("Chunk parse error for %s: %s", yf_sym, e)

        # Mark stocks with genuinely no Yahoo Finance listing as NO_DATA so they don't loop forever
        for stock, cycles in chunk:
            for cycle in cycles:
                if cycle.id is not None and cycle.id not in matched_cycle_ids:
                    to_upsert.append(
                        (
                            cycle.id,
                            self._build_placeholder_analysis(
                                stock,
                                cycle,
                                calc_date,
                                bucket_label="No price data",
                                data_source="NO_DATA",
                            ),
                        )
                    )

        if to_upsert:
            self.repo.upsert_latest_analyses(to_upsert)

        return len(matched_cycle_ids)

    @staticmethod
    def _compute_dma_series(
        all_bars: Sequence[NormalizedOHLC],
        visible_start: date,
        visible_end: date,
    ) -> List[Dict[str, Any]]:
        """Computes exact 20-DMA, 50-DMA, and 200-DMA on extended bars, then slices to the visible window."""
        ordered = sorted(all_bars, key=lambda b: b.date)
        closes = [float(b.close) for b in ordered]
        out: List[Dict[str, Any]] = []

        for idx, bar in enumerate(ordered):
            if bar.date < visible_start or bar.date > visible_end:
                continue
            dma20 = round(sum(closes[idx - 19 : idx + 1]) / 20.0, 2) if idx >= 19 else None
            dma50 = round(sum(closes[idx - 49 : idx + 1]) / 50.0, 2) if idx >= 49 else None
            dma200 = round(sum(closes[idx - 199 : idx + 1]) / 200.0, 2) if idx >= 199 else None
            out.append(
                {
                    "date": bar.date.isoformat(),
                    "open": round(float(bar.open), 2),
                    "high": round(float(bar.high), 2),
                    "low": round(float(bar.low), 2),
                    "close": round(float(bar.close), 2),
                    "volume": int(bar.volume or 0),
                    "dma20": dma20,
                    "dma50": dma50,
                    "dma200": dma200,
                }
            )
        return out

    def _fetch_fundamentals_cached(self, yf_symbol: str) -> Dict[str, Any]:
        """Fetches & caches (1 hr) Yahoo Finance info + quarterly/annual income statements."""
        now_ts = time.time()
        cached = self._valuation_cache.get(yf_symbol)
        if cached and (now_ts - cached[0]) < 3600:
            return cached[1]

        result: Dict[str, Any] = {
            "marketCap": None,
            "sharesOutstanding": None,
            "trailingPE": None,
            "priceToSales": None,
            "trailingEps": None,
            "ttmRevenuePoints": [],
            "ttmNetIncomePoints": [],
            "ttmEpsPoints": [],
        }

        try:
            import pandas as pd
            import yfinance as yf

            tk = yf.Ticker(yf_symbol)
            try:
                info = tk.info or {}
            except Exception:
                info = {}

            mcap = info.get("marketCap")
            shares = info.get("sharesOutstanding")
            if (not shares or shares <= 0) and mcap and info.get("currentPrice"):
                try:
                    shares = float(mcap) / float(info["currentPrice"])
                except Exception:
                    shares = None

            result["marketCap"] = float(mcap) if mcap and mcap > 0 else None
            result["sharesOutstanding"] = float(shares) if shares and shares > 0 else None
            result["trailingPE"] = (
                round(float(info["trailingPE"]), 2)
                if info.get("trailingPE") and float(info["trailingPE"]) > 0
                else None
            )
            result["priceToSales"] = (
                round(float(info["priceToSalesTrailing12Months"]), 2)
                if info.get("priceToSalesTrailing12Months") and float(info["priceToSalesTrailing12Months"]) > 0
                else None
            )
            result["trailingEps"] = (
                float(info["trailingEps"])
                if info.get("trailingEps") is not None
                else None
            )

            def _extract_row(df: Any, candidates: Sequence[str]) -> List[Tuple[date, float]]:
                if df is None or getattr(df, "empty", True):
                    return []
                idx_map = {str(k).strip().lower(): k for k in df.index}
                row_key = None
                for cand in candidates:
                    if cand.lower() in idx_map:
                        row_key = idx_map[cand.lower()]
                        break
                if row_key is None:
                    for norm, orig in idx_map.items():
                        if any(cand.lower() in norm for cand in candidates):
                            row_key = orig
                            break
                if row_key is None:
                    return []
                series = df.loc[row_key]
                pts: List[Tuple[date, float]] = []
                for col, val in series.items():
                    if pd.isna(val):
                        continue
                    try:
                        dt = col.date() if hasattr(col, "date") else date.fromisoformat(str(col)[:10])
                        pts.append((dt, float(val)))
                    except Exception:
                        continue
                pts.sort(key=lambda x: x[0])
                return pts

            def _build_ttm_from_quarterly(q_pts: List[Tuple[date, float]]) -> List[Tuple[date, float]]:
                if len(q_pts) < 4:
                    return []
                ttm: List[Tuple[date, float]] = []
                for i in range(3, len(q_pts)):
                    total = sum(v for _, v in q_pts[i - 3 : i + 1])
                    ttm.append((q_pts[i][0], total))
                return ttm

            def _merge_annual_and_quarterly(
                annual_pts: List[Tuple[date, float]],
                quarterly_ttm: List[Tuple[date, float]],
            ) -> List[Tuple[date, float]]:
                combined: Dict[date, float] = {d: v for d, v in annual_pts}
                for d, v in quarterly_ttm:
                    combined[d] = v
                return sorted(combined.items(), key=lambda x: x[0])

            try:
                q_stmt = tk.quarterly_income_stmt
            except Exception:
                q_stmt = None
            try:
                a_stmt = tk.income_stmt
            except Exception:
                a_stmt = None

            rev_keys = ["Total Revenue", "Operating Revenue", "Revenue"]
            ni_keys = [
                "Net Income",
                "Net Income Common Stockholders",
                "Net Income Continuous Operations",
            ]
            eps_keys = ["Diluted EPS", "Basic EPS"]

            q_rev = _build_ttm_from_quarterly(_extract_row(q_stmt, rev_keys))
            a_rev = _extract_row(a_stmt, rev_keys)
            result["ttmRevenuePoints"] = _merge_annual_and_quarterly(a_rev, q_rev)

            q_ni = _build_ttm_from_quarterly(_extract_row(q_stmt, ni_keys))
            a_ni = _extract_row(a_stmt, ni_keys)
            result["ttmNetIncomePoints"] = _merge_annual_and_quarterly(a_ni, q_ni)

            q_eps = _build_ttm_from_quarterly(_extract_row(q_stmt, eps_keys))
            a_eps = _extract_row(a_stmt, eps_keys)
            result["ttmEpsPoints"] = _merge_annual_and_quarterly(a_eps, q_eps)
        except Exception as e:
            logger.debug("Fundamentals fetch failed for %s: %s", yf_symbol, e)

        self._valuation_cache[yf_symbol] = (now_ts, result)
        return result

    def _build_valuation_payload(
        self,
        stock: Stock,
        visible_series: Sequence[Dict[str, Any]],
        current_price: float,
    ) -> Dict[str, Any]:
        """Builds Screener.in-style P/E and Market Cap/Sales time series with historical medians."""
        yf_sym = _yahoo_ticker_for_stock(stock)
        if not yf_sym:
            return {
                "marketCapCr": None,
                "currentPE": None,
                "currentMcapSales": None,
                "medianPE": None,
                "medianMcapSales": None,
                "peSeries": [],
                "mcapSalesSeries": [],
                "note": "Financial history unavailable for unresolved ticker.",
            }

        fund = self._fetch_fundamentals_cached(yf_sym)
        shares = fund.get("sharesOutstanding")
        mcap = fund.get("marketCap")
        if (not mcap or mcap <= 0) and shares and current_price > 0:
            mcap = shares * current_price

        mcap_cr = round(mcap / 1e7, 2) if mcap and mcap > 0 else None

        eps_pts: List[Tuple[date, float]] = list(fund.get("ttmEpsPoints") or [])
        ni_pts: List[Tuple[date, float]] = list(fund.get("ttmNetIncomePoints") or [])
        rev_pts: List[Tuple[date, float]] = list(fund.get("ttmRevenuePoints") or [])

        # If EPS series is empty but Net Income & shares exist, derive implied EPS
        if not eps_pts and ni_pts and shares and shares > 0:
            eps_pts = [(d, v / shares) for d, v in ni_pts]

        def _latest_at_or_before(pts: List[Tuple[date, float]], dt: date) -> Optional[float]:
            if not pts:
                return None
            val: Optional[float] = None
            for pdt, pv in pts:
                if pdt <= dt:
                    val = pv
                else:
                    break
            # Allow modest backfill (up to 365 days before earliest statement) so 1Yr/3Yr charts start smoothly
            if val is None and (pts[0][0] - dt).days <= 365:
                val = pts[0][1]
            return val

        pe_series: List[Dict[str, Any]] = []
        mcap_sales_series: List[Dict[str, Any]] = []

        for bar in visible_series:
            close = float(bar["close"])
            if close <= 0:
                continue
            dt = date.fromisoformat(bar["date"])

            eps = _latest_at_or_before(eps_pts, dt)
            if eps is not None and eps > 0:
                pe_val = close / eps
                if 0 < pe_val <= 1000:
                    pe_series.append({"date": bar["date"], "value": round(pe_val, 2)})

            rev = _latest_at_or_before(rev_pts, dt)
            if rev is not None and rev > 0 and shares and shares > 0:
                ms_val = (close * shares) / rev
                if 0 < ms_val <= 500:
                    mcap_sales_series.append({"date": bar["date"], "value": round(ms_val, 2)})

        median_pe = (
            round(statistics.median([p["value"] for p in pe_series]), 2)
            if pe_series
            else None
        )
        median_ms = (
            round(statistics.median([p["value"] for p in mcap_sales_series]), 2)
            if mcap_sales_series
            else None
        )

        current_pe = fund.get("trailingPE")
        if current_pe is None and pe_series:
            current_pe = pe_series[-1]["value"]

        current_ms = fund.get("priceToSales")
        if current_ms is None and mcap_sales_series:
            current_ms = mcap_sales_series[-1]["value"]

        return {
            "marketCapCr": mcap_cr,
            "currentPE": current_pe,
            "currentMcapSales": current_ms,
            "medianPE": median_pe,
            "medianMcapSales": median_ms,
            "peSeries": pe_series,
            "mcapSalesSeries": mcap_sales_series,
            "note": (
                "Computed from Yahoo Finance reported financials (typically 3–5 years of history for NSE/BSE stocks)."
                if (pe_series or mcap_sales_series)
                else "Historical financial statements were not returned by Yahoo Finance for this ticker."
            ),
        }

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

        # Auto-resolve numeric BSE codes on demand when opening their chart
        if _yahoo_ticker_for_stock(stock) is None and stock.id is not None:
            q = stock.company_name.strip() or stock.symbol
            found = search_indian_stock_online(q)
            if found:
                r_sym, _, r_exch = found
                if r_exch == ExchangePreference.NSE:
                    stock.nse_symbol = r_sym
                    stock.preferred_exchange = ExchangePreference.NSE
                    self.repo.update_stock_resolved_tickers([(stock.id, r_sym, None, "NSE")])
                else:
                    stock.bse_code = r_sym
                    stock.preferred_exchange = ExchangePreference.BSE
                    self.repo.update_stock_resolved_tickers([(stock.id, None, r_sym, "BSE")])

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
        # Fetch 310 extra calendar days (~205 trading days) so 20, 50, and 200 DMA start cleanly at Day 1
        dma_fetch_start = start_date - timedelta(days=310)
        ohlc = list(self.repo.get_cached_ohlc(stock.symbol, dma_fetch_start, end_date))

        needs_provider_fetch = False
        if not ohlc:
            needs_provider_fetch = True
        else:
            earliest_cached = ohlc[0].date
            if earliest_cached > dma_fetch_start + timedelta(days=25):
                needs_provider_fetch = True
            else:
                expected_min_bars = max(5, int((lookback_days + 310) * 0.40))
                if len(ohlc) < expected_min_bars:
                    needs_provider_fetch = True

        if needs_provider_fetch:
            new_bars = list(self.provider.get_historical_ohlc(stock, dma_fetch_start, end_date))
            if new_bars:
                self.repo.save_cached_ohlc(stock.symbol, new_bars)
                ohlc = list(self.repo.get_cached_ohlc(stock.symbol, dma_fetch_start, end_date)) or new_bars

        series_with_dma = self._compute_dma_series(ohlc, start_date, end_date)
        visible_ohlc = [b for b in ohlc if start_date <= b.date <= end_date]
        current_price, price_type, market_status = self.provider.get_current_price(stock)
        if current_price <= 0 and visible_ohlc:
            current_price = float(visible_ohlc[-1].close)

        valuation = self._build_valuation_payload(stock, series_with_dma, current_price)

        return {
            "stock": stock,
            "cycles": cycles,
            "analyses": analyses,
            "ohlc": visible_ohlc,
            "series_with_dma": series_with_dma,
            "current_price": current_price,
            "price_type": price_type,
            "market_status": market_status,
            "valuation": valuation,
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
