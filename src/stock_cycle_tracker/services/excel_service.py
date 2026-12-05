"""Excel & CSV import (instant bulk append-only), XNSE/XBOM ticker extraction, and export."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import io
import logging
from pathlib import Path
import re
from typing import Any, List, Optional, Sequence, Tuple, Union
import urllib.request

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import pandas as pd

from stock_cycle_tracker.domain.models import CycleAnalysis, ExchangePreference
from stock_cycle_tracker.services.cycle_service import CycleService

logger = logging.getLogger(__name__)

# Known non-Indian ISO 10383 MIC prefixes created by Microsoft Excel's Stocks Data Type
_FOREIGN_MIC_PREFIXES = {
    "XASX", "XMIL", "XTAI", "XNYS", "XNAS", "XKRX", "XLON", "XTKS",
    "XHKG", "XETR", "XPAR", "XSWX", "XTSE", "XAMS", "XSHG", "XSHE",
}


@dataclass
class ExcelRowData:
    row_index: int
    stock_name: str
    reference_date: date
    raw_date_str: str
    company_name: str = ""
    exchange: ExchangePreference = ExchangePreference.NSE
    watchlist_name: Optional[str] = None


@dataclass
class ExcelRowError:
    row_index: int
    raw_stock: str
    raw_date: str
    error_message: str


@dataclass
class ExcelImportResult:
    total_rows: int = 0
    valid_rows: List[ExcelRowData] = field(default_factory=list)
    invalid_rows: List[ExcelRowError] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def convert_google_sheets_url(url: str) -> str:
    url = url.strip()
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if match:
        doc_id = match.group(1)
        gid_match = re.search(r"[#&?]gid=([0-9]+)", url)
        export_url = f"https://docs.google.com/spreadsheets/d/{doc_id}/export?format=xlsx"
        if gid_match:
            export_url += f"&gid={gid_match.group(1)}"
        return export_url
    return url


def extract_symbol_and_company(
    raw_name: str,
    raw_symbol: str = "",
) -> Tuple[str, str, ExchangePreference, Optional[str]]:
    """
    Extracts (symbol, company_name, exchange, foreign_mic_error) cleanly from Excel cells.
    Handles:
      - Microsoft Excel Stocks Data Type:
          "20 MICRONS LIMITED (XNSE:20MICRONS)"         -> ("20MICRONS", "20 MICRONS LIMITED", NSE, None)
          "ADITYA BIRLA MONEY LIMITED (XBOM:532974)"    -> ("532974", "ADITYA BIRLA MONEY LIMITED", BSE, None)
          "ADANI ENTERPRISES LIMITED (XBOM:112599)"     -> ("512599", "ADANI ENTERPRISES LIMITED", BSE, None)  # BSE T+0 1xxxxx -> 5xxxxx
          "WAM CAPITAL LIMITED (XASX:WAM)"              -> ("", "WAM CAPITAL LIMITED", NSE, "XASX")
      - Separate Symbol + Stock Name columns
      - Dash / Pipe / Parentheses formats
    """
    sym_text = raw_symbol.strip()
    name_text = raw_name.strip()

    def _parse_token(raw_tok: str) -> Tuple[str, ExchangePreference, Optional[str]]:
        tok = raw_tok.strip()
        exch = ExchangePreference.NSE

        # Check explicit exchange prefix like XNSE:, XBOM:, NSE:, BSE:, BOM:, XASX:
        m_pre = re.match(r"^([A-Za-z]{2,6})\s*[:\-]\s*(.+)$", tok)
        if m_pre:
            prefix = m_pre.group(1).upper()
            rest = m_pre.group(2).strip()
            if prefix in _FOREIGN_MIC_PREFIXES:
                return "", ExchangePreference.NSE, prefix
            if prefix in ("XBOM", "BSE", "BOM"):
                exch = ExchangePreference.BSE
                tok = rest
            elif prefix in ("XNSE", "NSE"):
                exch = ExchangePreference.NSE
                tok = rest

        if re.search(r"\.(BO|BSE)$", tok, flags=re.IGNORECASE):
            exch = ExchangePreference.BSE
        tok = re.sub(r"\.(NS|BO|NSE|BSE)$", "", tok, flags=re.IGNORECASE)
        tok = re.sub(r"\-EQ$", "", tok, flags=re.IGNORECASE).strip().upper()

        # Numeric 6-digit codes are BSE scrip codes.
        # Microsoft Excel's Stocks data type maps BSE T+0 codes as 1xxxxx instead of 5xxxxx.
        if re.match(r"^\d{6}$", tok):
            exch = ExchangePreference.BSE
            if tok.startswith("1"):
                tok = "5" + tok[1:]

        return tok, exch, None

    if sym_text:
        tok, exch, foreign = _parse_token(sym_text)
        return tok, name_text, exch, foreign

    # 1. Parentheses pattern: "20 MICRONS LIMITED (XNSE:20MICRONS)" or "HDFC Bank (HDFCBANK)"
    paren_match = re.search(r"\(([^()]{1,40})\)\s*$", name_text)
    if paren_match:
        inside_raw = paren_match.group(1).strip()
        before = name_text[: paren_match.start()].strip(" -|:,")
        tok, exch, foreign = _parse_token(inside_raw)
        if foreign:
            return "", before or name_text, ExchangePreference.NSE, foreign
        if tok and re.match(r"^[A-Z0-9&\-_]+$", tok):
            return tok, before or tok, exch, None

    # 2. Separator pattern: "HDFC Bank - HDFCBANK" or "HDFCBANK | HDFC Bank"
    sep_match = re.split(r"\s+[\-\|–—:]\s+", name_text, maxsplit=1)
    if len(sep_match) == 2:
        left, right = sep_match[0].strip(), sep_match[1].strip()
        right_tok, right_exch, right_for = _parse_token(right)
        left_tok, left_exch, left_for = _parse_token(left)
        if right_for:
            return "", left, ExchangePreference.NSE, right_for
        if left_for:
            return "", right, ExchangePreference.NSE, left_for
        if re.match(r"^[A-Z0-9&\-]+$", right_tok) and " " not in right_tok and (" " in left or len(left) > len(right_tok)):
            return right_tok, left, right_exch, None
        if re.match(r"^[A-Z0-9&\-]+$", left_tok) and " " not in left_tok and (" " in right or len(right) > len(left_tok)):
            return left_tok, right, left_exch, None

    # 3. Single plain value (ticker like "UDAICEMENT" or company name like "Capillary Technologies")
    tok, exch, foreign = _parse_token(name_text)
    if foreign:
        return "", name_text, ExchangePreference.NSE, foreign
    if " " not in tok and re.match(r"^[A-Z0-9&\-]+$", tok):
        return tok, "", exch, None
    return name_text, name_text, ExchangePreference.NSE, None


class ExcelService:
    """Handles Excel/CSV ingestion (instant append-only bulk import) and analytical export."""

    SYMBOL_COL_VARIANTS = [
        "nse symbol", "nse ticker", "symbol", "ticker", "stock symbol",
        "nse", "nse code", "bse code", "scrip code", "trading symbol",
    ]
    STOCK_COL_VARIANTS = [
        "stock name", "stock", "company", "company name", "instrument",
        "script", "scrip", "security", "name",
        "stock symbol", "symbol", "ticker", "nse symbol", "bse code",
    ]
    DATE_COL_VARIANTS = [
        "reference date", "date", "ld", "last date", "ref date",
        "research date", "anchor date", "cycle date", "listing date",
        "entry date", "start date", "buy date", "high date",
    ]
    WATCHLIST_COL_VARIANTS = [
        "watchlist", "watchlist name", "list", "group", "bucket group",
    ]

    @staticmethod
    def _excel_serial_to_date(serial: float) -> Optional[date]:
        if 25000 <= serial <= 75000:
            try:
                return date(1899, 12, 30) + timedelta(days=int(serial))
            except Exception:
                return None
        return None

    def _parse_date(self, val: Any) -> Optional[date]:
        if val is None or (not isinstance(val, (date, datetime)) and pd.isna(val)):
            return None
        if isinstance(val, (datetime, pd.Timestamp)):
            return val.date()
        if isinstance(val, date):
            return val

        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return self._excel_serial_to_date(float(val))

        val_str = str(val).strip()
        if not val_str or val_str.lower() in ("nan", "nat", "none", "null", "-"):
            return None

        if re.match(r"^\d{5}(\.0+)?$", val_str):
            serial_dt = self._excel_serial_to_date(float(val_str))
            if serial_dt:
                return serial_dt

        val_str = val_str.replace(" ", " ")
        val_str = re.sub(r"[–—]", "-", val_str)
        val_str = re.sub(r"(\d+)(st|nd|rd|th)", r"", val_str, flags=re.IGNORECASE)
        val_str = re.sub(r"\s+", " ", val_str).strip()

        date_only = re.sub(
            r"[T\s]+\d{1,2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$",
            "",
            val_str,
        ).strip()

        formats = [
            "%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y", "%d-%B-%y",
            "%d %b %Y", "%d %B %Y", "%d %b %y", "%d %B %y",
            "%d-%m-%Y", "%d-%m-%y", "%Y-%m-%d",
            "%d/%m/%Y", "%d/%m/%y", "%d.%m.%Y", "%d.%m.%y",
            "%Y/%m/%d", "%Y.%m.%d",
            "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y",
            "%d %b, %Y", "%d %B, %Y",
            "%m/%d/%Y", "%m-%d-%Y",
        ]
        for candidate in (date_only, val_str):
            for fmt in formats:
                try:
                    return datetime.strptime(candidate, fmt).date()
                except ValueError:
                    pass

        try:
            parsed = pd.to_datetime(date_only, dayfirst=True, errors="coerce")
            if pd.notna(parsed):
                dt = parsed.date()
                if 1990 <= dt.year <= date.today().year + 1:
                    return dt
        except Exception:
            pass

        return None

    def validate_and_parse_url(self, raw_url: str) -> ExcelImportResult:
        result = ExcelImportResult()
        clean_url = convert_google_sheets_url(raw_url.strip())
        try:
            req = urllib.request.Request(
                clean_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                content_bytes = resp.read()
                return self.validate_and_parse_upload(content_bytes)
        except Exception as e:
            result.warnings.append(
                f"Failed to download file from URL ({e}). Ensure the link has public view access."
            )
            return result

    @staticmethod
    def _read_dataframe(file_input: Union[str, Path, bytes, io.BytesIO]) -> pd.DataFrame:
        if isinstance(file_input, (str, Path)):
            path_str = str(file_input)
            if path_str.lower().endswith(".csv"):
                return pd.read_csv(path_str)
            return pd.read_excel(path_str)

        raw_bytes = file_input if isinstance(file_input, bytes) else file_input.getvalue()
        try:
            return pd.read_excel(io.BytesIO(raw_bytes))
        except Exception:
            return pd.read_csv(io.BytesIO(raw_bytes))

    def validate_and_parse_upload(
        self,
        file_input: Union[str, Path, bytes, io.BytesIO],
    ) -> ExcelImportResult:
        result = ExcelImportResult()

        try:
            if isinstance(file_input, (str, Path)) and (
                str(file_input).startswith("http://") or str(file_input).startswith("https://")
            ):
                return self.validate_and_parse_url(str(file_input))
            df = self._read_dataframe(file_input)
        except Exception as e:
            result.warnings.append(f"Failed to read file: {e}. Upload a valid .xlsx, .xls, or .csv file.")
            return result

        df = df.dropna(how="all")
        if df.empty:
            result.warnings.append("The uploaded sheet is empty.")
            return result

        col_map = {re.sub(r"\s+", " ", str(c).strip().lower()): c for c in df.columns}

        symbol_col = next((col_map[v] for v in self.SYMBOL_COL_VARIANTS if v in col_map), None)
        stock_col = next((col_map[v] for v in self.STOCK_COL_VARIANTS if v in col_map), None)
        date_col = next((col_map[v] for v in self.DATE_COL_VARIANTS if v in col_map), None)
        watchlist_col = next((col_map[v] for v in self.WATCHLIST_COL_VARIANTS if v in col_map), None)

        if not symbol_col:
            for norm, orig in col_map.items():
                if any(k in norm for k in ("symbol", "ticker", "nse")):
                    symbol_col = orig
                    break
        if not stock_col:
            for norm, orig in col_map.items():
                if any(k in norm for k in ("stock", "company", "scrip", "script", "symbol", "ticker")):
                    stock_col = orig
                    break
        if not date_col:
            for norm, orig in col_map.items():
                if "date" in norm or norm == "ld":
                    date_col = orig
                    break

        if (not stock_col and not symbol_col) or not date_col:
            result.warnings.append(
                f"Missing required columns. Found: {list(df.columns)}. "
                "Please include 'Stock Name' (and optionally 'NSE Symbol') plus 'Reference Date'."
            )
            return result

        result.total_rows = len(df)
        today = date.today()
        seen_keys = set()

        for idx, row in df.iterrows():
            row_num = int(idx) + 2
            raw_name = row[stock_col] if stock_col else None
            raw_sym = row[symbol_col] if (symbol_col and symbol_col != stock_col) else None
            raw_date = row[date_col]
            raw_wl = row[watchlist_col] if watchlist_col else None

            name_str = "" if (raw_name is None or pd.isna(raw_name)) else str(raw_name).strip()
            sym_str = "" if (raw_sym is None or pd.isna(raw_sym)) else str(raw_sym).strip()

            if not name_str and not sym_str:
                result.invalid_rows.append(
                    ExcelRowError(row_num, "", str(raw_date), f"Row {row_num}: Stock name/symbol is empty.")
                )
                continue

            extracted_sym, extracted_company, exch, foreign_mic = extract_symbol_and_company(name_str, sym_str)
            if foreign_mic:
                result.invalid_rows.append(
                    ExcelRowError(
                        row_num,
                        name_str,
                        str(raw_date),
                        f"Row {row_num} ({name_str}): Non-Indian exchange '{foreign_mic}' skipped — replace with NSE/BSE ticker.",
                    )
                )
                continue

            if not extracted_sym:
                result.invalid_rows.append(
                    ExcelRowError(row_num, name_str, str(raw_date), f"Row {row_num}: Could not read stock symbol.")
                )
                continue

            parsed_dt = self._parse_date(raw_date)
            if not parsed_dt:
                result.invalid_rows.append(
                    ExcelRowError(
                        row_num,
                        extracted_sym,
                        str(raw_date),
                        f"Row {row_num} ({extracted_sym}): Could not read date '{raw_date}'. Use formats like 04-Jun-2024 or 04/06/2024.",
                    )
                )
                continue

            if parsed_dt > today:
                result.invalid_rows.append(
                    ExcelRowError(row_num, extracted_sym, str(raw_date), f"Row {row_num} ({extracted_sym}): Reference date cannot be in the future.")
                )
                continue

            if parsed_dt.year < 1990:
                result.invalid_rows.append(
                    ExcelRowError(row_num, extracted_sym, str(raw_date), f"Row {row_num} ({extracted_sym}): Reference date must be after 1990.")
                )
                continue

            wl_name = (
                None
                if (raw_wl is None or pd.isna(raw_wl) or not str(raw_wl).strip())
                else str(raw_wl).strip()
            )

            pair_key = (extracted_sym.upper(), parsed_dt, wl_name or "")
            if pair_key in seen_keys:
                result.warnings.append(f"Row {row_num}: Duplicate ({extracted_sym}, {parsed_dt}) skipped.")
                continue
            seen_keys.add(pair_key)

            result.valid_rows.append(
                ExcelRowData(
                    row_index=row_num,
                    stock_name=extracted_sym,
                    reference_date=parsed_dt,
                    raw_date_str=str(raw_date),
                    company_name=extracted_company,
                    exchange=exch,
                    watchlist_name=wl_name,
                )
            )

        return result

    def import_validated_rows(
        self,
        cycle_service: CycleService,
        valid_rows: List[ExcelRowData],
        user_id: Optional[int] = None,
        watchlist_id: Optional[int] = None,
    ) -> Tuple[int, List[CycleAnalysis]]:
        """
        Instant, append-only bulk import: saves all valid stocks & cycles in ONE fast DB
        transaction (completing 2,000+ rows in ~1-2 seconds) and kicks off background
        batch price syncing so the browser never times out.
        """
        if not valid_rows:
            return 0, []

        # For very small uploads (<= 10 rows), use full synchronous resolution & fetch
        if len(valid_rows) <= 10:
            imported_count = 0
            analyses: List[CycleAnalysis] = []
            for item in valid_rows:
                try:
                    target_wl_id = watchlist_id
                    if item.watchlist_name:
                        wl = cycle_service.repo.get_or_create_watchlist_by_name(
                            item.watchlist_name, user_id=user_id
                        )
                        target_wl_id = wl.id
                    _, _, analysis = cycle_service.add_stock_cycle(
                        query=item.stock_name,
                        reference_date=item.reference_date,
                        company_name=item.company_name,
                        user_id=user_id,
                        watchlist_id=target_wl_id,
                    )
                    analyses.append(analysis)
                    imported_count += 1
                except Exception as e:
                    logger.warning(f"Failed to import row {item.row_index} ({item.stock_name}): {e}")
            return imported_count, analyses

        # Large Excel upload: resolve watchlist IDs once, then bulk-insert in 1 DB transaction
        wl_cache: dict[str, int] = {}
        bulk_items: List[Tuple[str, str, ExchangePreference, date, Optional[int]]] = []
        affected_wl_ids = set()

        for item in valid_rows:
            target_wl_id = watchlist_id
            if item.watchlist_name:
                key = item.watchlist_name.lower()
                if key not in wl_cache:
                    wl = cycle_service.repo.get_or_create_watchlist_by_name(
                        item.watchlist_name, user_id=user_id
                    )
                    wl_cache[key] = wl.id
                target_wl_id = wl_cache[key]
            affected_wl_ids.add(target_wl_id)
            bulk_items.append(
                (
                    item.stock_name,
                    item.company_name or item.stock_name,
                    item.exchange,
                    item.reference_date,
                    target_wl_id,
                )
            )

        imported_count = cycle_service.repo.bulk_upsert_stocks_and_cycles(
            bulk_items, user_id=user_id
        )

        # Kick off background batch price sync immediately
        for wl_id in affected_wl_ids:
            cycle_service.trigger_background_sync(user_id=user_id, watchlist_id=wl_id)

        return imported_count, []

    @staticmethod
    def _format_last_touch_date(item: CycleAnalysis) -> str:
        if item.last_touched_ref_high_date is None:
            return "NA"
        dt_str = item.last_touched_ref_high_date.strftime("%d-%b-%Y")
        return dt_str if item.ref_high_retested else f"{dt_str} (LD)"

    def export_analyses_to_excel(
        self,
        analyses: Sequence[CycleAnalysis],
        output_target: Optional[Union[str, Path, io.BytesIO]] = None,
    ) -> bytes:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Cycle Analysis"

        headers = [
            "S.No.",
            "Watchlist",
            "Stock Name",
            "Company Name",
            "Cycle",
            "Original Reference Date",
            "Recurring Reference Date",
            "Actual Reference Trading Date",
            "Exchange",
            "Reference High",
            "Reference Low",
            "Current Price",
            "Price Type",
            "Calculation Date",
            "% Change",
            "Bucket",
            "Last Touched LD High",
            "Days Since Touch",
            "Cycle Start",
            "Cycle End",
            "Data Source",
            "Last Data Refresh",
        ]

        header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        data_font = Font(name="Segoe UI", size=10)
        border_thin = Side(border_style="thin", color="E2E8F0")
        data_border = Border(top=border_thin, left=border_thin, right=border_thin, bottom=border_thin)

        ws.append(headers)
        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
        ws.row_dimensions[1].height = 28

        for idx, item in enumerate(analyses, start=1):
            days_val: Any = (
                item.days_since_ref_high_touch
                if item.days_since_ref_high_touch is not None
                else "NA"
            )
            row_data = [
                idx,
                item.watchlist_name or "Watchlist 1",
                item.stock_symbol,
                item.company_name,
                f"Cycle {item.cycle_number}",
                item.original_reference_date.strftime("%d-%b-%Y"),
                item.recurring_reference_date.strftime("%d-%b"),
                item.actual_reference_trading_date.strftime("%d-%b-%Y"),
                item.exchange,
                item.reference_high,
                item.reference_low,
                item.current_price,
                item.price_type.value,
                item.calculation_date.strftime("%d-%b-%Y"),
                item.percentage_change / 100.0,
                item.bucket,
                self._format_last_touch_date(item),
                days_val,
                item.cycle_start_date.strftime("%d-%b-%Y"),
                item.cycle_end_date.strftime("%d-%b-%Y"),
                item.data_source,
                item.last_data_refresh.strftime("%Y-%m-%d %H:%M:%S"),
            ]
            ws.append(row_data)
            row_idx = idx + 1
            ws.row_dimensions[row_idx].height = 20

            for col_num in range(1, len(headers) + 1):
                c = ws.cell(row=row_idx, column=col_num)
                c.font = data_font
                c.border = data_border
                if col_num in (1, 5, 9, 13, 14, 17, 18):
                    c.alignment = Alignment(horizontal="center", vertical="center")
                elif col_num in (10, 11, 12):
                    c.number_format = "₹#,##0.00"
                    c.alignment = Alignment(horizontal="right", vertical="center")
                elif col_num == 15:
                    c.number_format = "+0.00%;-0.00%;0.00%"
                    c.alignment = Alignment(horizontal="right", vertical="center")
                else:
                    c.alignment = Alignment(horizontal="left", vertical="center")

        for col in ws.columns:
            max_len = max((len(str(cell.value or "")) for cell in col), default=0)
            col_letter = get_column_letter(col[0].column)
            ws.column_dimensions[col_letter].width = max(max_len + 4, 12)

        bio = io.BytesIO()
        wb.save(bio)
        content_bytes = bio.getvalue()

        if output_target:
            if isinstance(output_target, (str, Path)):
                Path(output_target).write_bytes(content_bytes)
            elif isinstance(output_target, io.BytesIO):
                output_target.write(content_bytes)

        return content_bytes
