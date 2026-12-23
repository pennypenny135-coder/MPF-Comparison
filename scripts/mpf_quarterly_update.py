#!/usr/bin/env python3
"""
MPF 積金局季度數據更新腳本
==========================

用途
----
自動抓取積金局（MPFA）最新公開的成分基金月度單位價格，
計算「每季當季回報」與「年初至今累積回報」，
並生成內建資料集 Excel 供 MPF-Comparison 網站使用。

設計原則
--------
1. **全自動**：腳本自行探測最新已發佈月份，不需人手改代碼。
2. **官方數據優先**：曆年回報取自積金局官方 Fund Information Table
   （含派息調整，不可由單位價格自行推算）。
3. **冪等**：同一月份重複執行結果一致，不會重複新增資料集。
4. **不破壞舊資料**：既有年度對比資料集保留，新季度以新檔案／新 tab 加入。

月份發佈規律
------------
MPFA 約於每月 15–16 號上載上個月的成分基金價格。
因此每季的完整數據會在季尾後約一個半月齊備：

    1月22日 執行 → 可取到 上一年 12 月（完整曆年）→ 年度對比更新為 N-1..N
    4月22日 執行 → 可取到 本年 3 月 → Q1
    7月22日 執行 → 可取到 本年 6 月 → Q2
   10月22日 執行 → 可取到 本年 9 月 → Q3

用法
----
    python3 scripts/mpf_quarterly_update.py            # 抓最新資料並更新
    python3 scripts/mpf_quarterly_update.py --dry-run  # 只檢查不寫檔
    python3 scripts/mpf_quarterly_update.py --year 2027 --through 6
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable

# ─── 常數 ──────────────────────────────────────────────────────────────────────

MONTHS_EN = ["jan", "feb", "mar", "apr", "may", "jun",
              "jul", "aug", "sep", "oct", "nov", "dec"]
MONTHS_ZH = ["一月", "二月", "三月", "四月", "五月", "六月",
              "七月", "八月", "九月", "十月", "十一月", "十二月"]

# MPFA 每月基金價格（英文版，結構最穩定）
PRICE_URL = ("https://www.mpfa.org.hk/-/media/files/information-centre/"
             "fund-information/monthly-fund-price/"
             "consolidated_list_for_{mon}_{yy}_read_only.xls")

# 積金局官方 Fund Information Table（曆年回報 + 基金元數據）
# 端點由 mpp_list.jsp 的 download() 函數指定；需帶 session cookie。
MFP_LIST_URL = "https://mfp.mpfa.org.hk/eng/mpp_list.jsp"
MFP_DOWNLOAD_URL = "https://mfp.mpfa.org.hk/eng/mpp_download_excel.jsp"

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
PUBLIC_DATA_DIR = REPO_ROOT / "public" / "data"
CACHE_DIR = Path(tempfile.gettempdir()) / "mpf_quarterly_cache"

# 網站預設保留的年度對比起始年
BASE_YEAR = 2021


def log(msg: str) -> None:
    print(f"[mpf-update] {msg}", flush=True)


# ─── HTTP ─────────────────────────────────────────────────────────────────────

def http_get(url: str, *, referer: str | None = None,
             cookies: dict[str, str] | None = None,
             timeout: int = 90) -> bytes:
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)
    if referer:
        req.add_header("Referer", referer)
    if cookies:
        req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def get_cookies(url: str) -> dict[str, str]:
    """抓取網站 session cookie（MPFA 用作簡單的存取控制）。"""
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)
    cookies: dict[str, str] = {}
    with urllib.request.urlopen(req, timeout=60) as resp:
        for header in resp.headers.get_all("Set-Cookie") or []:
            part = header.split(";")[0].strip()
            if "=" in part:
                k, v = part.split("=", 1)
                cookies[k.strip()] = v.strip()
    return cookies


# ─── 價格檔下載 ────────────────────────────────────────────────────────────────

def is_english_name(name: str) -> bool:
    """判斷是否為英文名（英文行通常不含中文字元）。"""
    return not re.search(r"[一-鿿]", name)


@dataclass
class PriceTable:
    """某個月份的全體基金單位價格。"""
    month_key: str                 # 例如 "2026-11"
    as_at: str                     # 例如 "30.11.2026"
    prices: dict[tuple[str, str, str], float] = field(default_factory=dict)

    def get(self, key: tuple[str, str, str]) -> float | None:
        return self.prices.get(key)


def price_url(year: int, month: int) -> str:
    return PRICE_URL.format(mon=MONTHS_EN[month - 1], yy=f"{year % 100:02d}")


def fetch_price_table(year: int, month: int, *, use_cache: bool = True) -> PriceTable | None:
    """下載並解析某個月的單位價格檔。已發佈回傳表，未發佈回傳 None。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = f"{year:04d}-{month:02d}"
    cache_file = CACHE_DIR / f"price_{key}.xls"

    raw: bytes | None = None
    if use_cache and cache_file.exists():
        raw = cache_file.read_bytes()
        if raw[:20].lstrip().lower().startswith((b"<!doctype", b"<html")):
            log(f"{key}: 快取為錯誤回應，重新下載")
            cache_file.unlink()
            raw = None
        else:
            log(f"{key}: 使用本機快取")
    if raw is None:
        url = price_url(year, month)
        try:
            raw = http_get(url)
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                log(f"{key}: 官方尚未發佈（HTTP {e.code}）")
                return None
            raise
        except urllib.error.URLError as e:
            log(f"{key}: 下載失敗（{e.reason}）")
            return None
        # 未發佈時 MPFA 會回傳 404 HTML 頁而非 xls，需先辨識
        if raw[:20].lstrip().lower().startswith((b"<!doctype", b"<html")):
            log(f"{key}: 官方尚未發佈（返回網頁而非 Excel）")
            return None
        cache_file.write_bytes(raw)
        log(f"{key}: 下載成功（{len(raw):,} bytes）")

    try:
        import xlrd
    except ImportError:
        log("缺少 xlrd 套件，請先 pip install xlrd")
        return None

    try:
        book = xlrd.open_workbook(file_contents=raw)
    except Exception as e:  # noqa: BLE001
        log(f"{key}: 解析失敗（{e}）")
        return None

    sheet = book.sheet_by_index(0)
    prices: dict[tuple[str, str, str], float] = {}
    as_at = ""
    last_trustee = ""
    last_scheme = ""
    for row in range(sheet.nrows):
        # 找 "as at dd.mm.yyyy" 標題行
        for col in range(min(sheet.ncols, 6)):
            text = str(sheet.cell_value(row, col)).strip()
            m = re.search(r"as at\s+(\d{2})\.(\d{2})\.(\d{4})", text, re.I)
            if m:
                as_at = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
        if row < 7:
            continue

        # 官方檔結構：每隻基金兩行 —
        #   英文行：col0=trustee(全名) col1=scheme(英文) col2=fund(英文) col3=價格
        #   中文行：col0=受託人(中文) col1=計劃(中文) col2=基金(中文) col3=空
        # 同一計劃的多隻基金，其後的行只有 col2 有內容，故 trustee/scheme 需向上沿用。
        trustee = str(sheet.cell_value(row, 0)).strip()
        scheme = str(sheet.cell_value(row, 1)).strip()
        fund = str(sheet.cell_value(row, 2)).strip()
        try:
            price = float(str(sheet.cell_value(row, 3)).strip())
        except (ValueError, IndexError):
            price = None

        # 沒有價格的行（中文行）直接跳過，且不可污染沿用的 trustee/scheme
        if price is None or not fund:
            continue
        # 只取英文行（中文行無價格，已被上面排除；此處再以文字判斷雙重保險）
        if not is_english_name(fund):
            continue

        # 本行若沒有 trustee/scheme，沿用上一隻英文基金的
        if not trustee:
            trustee = last_trustee
        if not scheme:
            scheme = last_scheme
        if not (trustee and scheme and fund):
            continue

        prices[(trustee, scheme, fund)] = price
        last_trustee, last_scheme = trustee, scheme

    if not prices:
        log(f"{key}: 檔內無有效價格")
        return None

    log(f"{key}: 解析到 {len(prices)} 筆基金價格（as at {as_at or '未標示'}）")
    return PriceTable(month_key=key, as_at=as_at, prices=prices)


def probe_latest_available(today: date | None = None) -> tuple[int, int]:
    """探測最新已發佈的月份。

    MPFA 約於次月 15–16 號上載，故當月 20 號之後才可能有上月數據。
    這裡從上個月開始向前回溯，最多找 4 個月。
    """
    today = today or date.today()
    y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    for _ in range(4):
        if fetch_price_table(y, m, use_cache=False) is not None:
            return y, m
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    raise SystemExit("找不到任何已發佈的月度價格檔，請檢查網絡或稍後再試")


# ─── 官方 Fund Information Table（曆年回報 + 元數據）─────────────────────────

def _download_official_table(lang: str) -> tuple[dict[int, dict], int | None]:
    """下載積金局官方 Fund Information Table（指定語言），回傳 {行號: 該行資料}。

    英文版用於跟月度價格檔匹配（名稱一致）；中文版用於顯示。
    兩者由同一資料源、同一排序產生，故行號一一對應（已實測驗證）。
    """
    base = "https://mfp.mpfa.org.hk"
    list_url = f"{base}/{lang}/mpp_list.jsp"
    dl_url = f"{base}/{lang}/mpp_download_excel.jsp"

    try:
        cookies = get_cookies(list_url)
    except Exception as e:  # noqa: BLE001
        log(f"取得 session cookie 失敗：{e}")
        cookies = {}

    query = ("showType=All&fundTypes=&fundSubTypes=&schemes=&trustees=&"
             "topTen=&tenthValHid=&showRisk=CLASS&doSorting=true&"
             "sort_field=&sort_type=&sort_field_str=&sort_type_str=&"
             "isLowFeeFundList=&isDisFundLists=")
    try:
        raw = http_get(dl_url + "?" + query, referer=list_url, cookies=cookies)
    except Exception as e:  # noqa: BLE001
        log(f"官方資料表（{lang}）下載失敗：{e}")
        return {}, None

    try:
        import openpyxl
    except ImportError:
        log("缺少 openpyxl 套件")
        return {}, None

    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001
        log(f"官方資料表（{lang}）解析失敗：{e}")
        return {}, None

    ws = wb.worksheets[0]

    # 找表頭行：含有 'Calendar Year Return' 或 '曆年回報'
    header_row = None
    year_cols: dict[int, int] = {}
    for r in range(1, min(ws.max_row, 30) + 1):
        vals = [ws.cell(r, c).value for c in range(1, min(ws.max_column, 20) + 1)]
        labels = [str(v) for v in vals if v is not None]
        if any("Calendar Year Return" in v or "曆年回報" in v for v in labels):
            header_row = r
            for c in range(1, min(ws.max_column, 20) + 1):
                text = str(ws.cell(r, c).value or "")
                m = re.search(r"(?:19|20)(\d{2})\s*$", text.strip())
                if m and ("Calendar Year Return" in text or "曆年回報" in text):
                    year_cols[2000 + int(m.group(1))] = c
            break

    if header_row is None or not year_cols:
        log(f"官方資料表（{lang}）：找不到曆年回報欄位")
        return {}, None

    out: dict[int, dict] = {}
    for r in range(header_row + 1, ws.max_row + 1):
        scheme = ws.cell(r, 1).value
        fund = ws.cell(r, 2).value
        if not scheme or not fund:
            continue

        calendar: dict[int, float | None] = {}
        for year, col in year_cols.items():
            raw_val = ws.cell(r, col).value
            try:
                text = str(raw_val).replace(",", "").replace("%", "").strip()
                calendar[year] = float(text) if text not in ("", "n.a.", "None") else None
            except (TypeError, ValueError):
                calendar[year] = None

        out[r] = {
            "scheme": str(scheme).strip(),
            "fund": str(fund).strip(),
            "trustee": ws.cell(r, 3).value,
            "fundType": ws.cell(r, 4).value,
            "launchDate": ws.cell(r, 5).value,
            "fundSizeMillion": ws.cell(r, 6).value,
            "riskLevel": ws.cell(r, 7).value,
            "fer": ws.cell(r, 8).value,
            "calendar": calendar,
        }

    log(f"官方資料表（{lang}）：表頭行 {header_row}，曆年回報年份 {sorted(year_cols)}，{len(out)} 隻基金")
    return out, header_row


def fetch_official_info_table() -> dict[int, dict]:
    """下載官方 Fund Information Table（英文 + 中文），按行號合併。

    回傳 {行號: {英文名, 中文名, 元數據, calendar}}。
    曆年回報以英文表為準（與月度價格檔名稱一致），中文名由中文表補上。
    """
    log("下載官方 Fund Information Table（曆年回報來源）…")
    en_rows, _ = _download_official_table("eng")
    if not en_rows:
        return {}
    tc_rows, _ = _download_official_table("tch")

    merged: dict[int, dict] = {}
    for row_no, info in en_rows.items():
        tc = tc_rows.get(row_no)
        merged[row_no] = {
            **info,
            "scheme_cn": tc["scheme"] if tc else info["scheme"],
            "fund_cn": tc["fund"] if tc else info["fund"],
            "trustee_cn": tc["trustee"] if tc else info["trustee"],
            "fundType_cn": tc["fundType"] if tc else info["fundType"],
        }

    if tc_rows:
        log(f"已合併中文名稱（{len(tc_rows)} 行對應）")
    else:
        log("⚠️  未能取得中文表，將退回英文名稱顯示")

    return merged


# ─── 曆年回報歸檔 ─────────────────────────────────────────────────────────────

ARCHIVE_FILE = DATA_DIR / "calendar-archive.json"


def archive_key(scheme: str, fund: str) -> str:
    """跨年度穩定的基金識別碼（用正規化名，容忍空白／破折號差異）。"""
    return f"{normalize_name(scheme)}|{normalize_name(fund)}"


def load_calendar_archive() -> dict[str, dict[str, float]]:
    """讀取歷年曆年回報歸檔。

    積金局官方表每年只保留近 5 個曆年（例如 2026 年底會變成 2022–2026，
    2021 就會消失），故每次更新都把新數據寫入歸檔，
    確保歷年對比不會因官方滾動而遺失舊年份。
    """
    if not ARCHIVE_FILE.exists():
        return {}
    try:
        data = json.loads(ARCHIVE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        log(f"⚠️  曆年回報歸檔讀取失敗（{e}），將重新建立")
        return {}
    return data if isinstance(data, dict) else {}


def save_calendar_archive(archive: dict[str, dict[str, float]]) -> None:
    ARCHIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ARCHIVE_FILE.write_text(
        json.dumps(archive, ensure_ascii=False, indent=0, sort_keys=True),
        encoding="utf-8")
    years = sorted({int(y) for v in archive.values() for y in v})
    log(f"曆年回報歸檔已更新：{len(archive)} 隻基金，年份 {years}")


# ─── 基金匹配 ─────────────────────────────────────────────────────────────────

def build_price_index(tables: Iterable[PriceTable]) -> dict[str, dict]:
    """建立 fund 名 → {price_key: price} 索引。

    價格檔同一計劃有中英文兩行，故以英文行為準；
    官方表用英文 (scheme, fund)，故以英文 fund 名匹配。
    """
    index: dict[str, dict[tuple[str, str, str], float]] = defaultdict(dict)
    for table in tables:
        for key, price in table.prices.items():
            index[key[2]][key] = price
    return index


def normalize_name(name: str) -> str:
    """把官方表與價格檔的名稱差異正規化。

    MFP 匯出與月度價格檔對同一基金的名稱常見差異：
      - 連續空白：「BCOM Guaranteed  (CF) Fund」vs「... (CF) Fund」
      - 破折號／連字號：SuperTrust Plus vs SuperTrust+ / SuperTrust-Plus
      - 大小寫與全形括號
    """
    text = name.strip().lower()
    # 破折號家族統一為空白
    text = re.sub(r"[\u2010-\u2015\uff0d\u2013\u2014\-_/]+", " ", text)
    # 移除所有空白
    text = re.sub(r"\s+", "", text)
    return text


def match_official_to_prices(official: dict[int, dict],
                             tables: list[PriceTable]
                             ) -> dict[int, tuple[str, str, str]]:
    """把官方表的行號對應到價格檔的 (trustee, scheme, fund)。

    官方表用英文 (scheme, fund)，價格檔用英文全名；兩者空白與破折號格式
    偶有差異，故以正規化後的名稱比對。
    """
    all_keys: set[tuple[str, str, str]] = set()
    for table in tables:
        all_keys.update(table.prices.keys())

    # 正規化索引：(normalized_scheme, normalized_fund) -> [key, ...]
    norm_index: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
    for key in all_keys:
        norm_index[(normalize_name(key[1]), normalize_name(key[2]))].append(key)

    matched: dict[int, tuple[str, str, str]] = {}
    for row_no, info in official.items():
        nk = (normalize_name(info["scheme"]), normalize_name(info["fund"]))
        candidates = norm_index.get(nk)
        if not candidates:
            continue
        if len(candidates) == 1:
            matched[row_no] = candidates[0]
            continue
        # 多個候選（不同計劃同名基金）→ 逐一嘗試以原始名比對
        for cand in candidates:
            if cand[1] == info["scheme"] and cand[2] == info["fund"]:
                matched[row_no] = cand
                break
        else:
            matched[row_no] = candidates[0]
    return matched


# ─── 回報計算 ─────────────────────────────────────────────────────────────────

def pct(end: float | None, base: float | None) -> float | None:
    """(期末 ÷ 期初 − 1) × 100"""
    if end is None or base is None or not base:
        return None
    return round((end / base - 1) * 100, 2)


@dataclass
class QuarterSpec:
    year: int
    quarter: int          # 1..4
    end_month: int        # 3, 6, 9, 12
    label: str            # 例如 "2026 Q1"

    @property
    def base_month(self) -> int:
        """上季尾月份；Q1 的基準是上一年 12 月。"""
        return 12 if self.quarter == 1 else self.end_month - 3


@dataclass
class DatasetPlan:
    year: int
    through_month: int          # 最新有數據的月份
    quarters: list[QuarterSpec]
    file_stem: str              # 例如 "2026-01-11"
    tab_label: str              # 例如 "2026 年 1–11 月"


def plan_dataset(year: int, through_month: int) -> DatasetPlan:
    """依最新月份決定要產出的季度組合與檔名。

    季度納入規則：只要該季已開始且有數據即納入。
      Q1 = 1–3 月, Q2 = 4–6 月, Q3 = 7–9 月, Q4 = 10–12 月
    例如最新為 11 月 → 納入 Q1–Q4（Q4 只有 10–11 月，標註「截到11月」）。

    檔名與 tab id 規則：**每年一個資料集**，季度更新時覆蓋同一檔案。
      檔名 → 「{year}.xlsx」；tab id → 「{year}」
      顯示標籤 → 未足年「2027 年 1–6 月」、足全年「2027 年」
    如此每年只有一個 tab，季度更新不會堆疊出大量重複 tab，
    且使用者的選取偏好（按 dataset id 儲存）不會失效。
    """
    quarters: list[QuarterSpec] = []
    for q, end_m, start_m in ((1, 3, 1), (2, 6, 4), (3, 9, 7), (4, 12, 10)):
        if through_month >= start_m:
            quarters.append(QuarterSpec(year=year, quarter=q, end_month=end_m,
                                        label=f"{year} Q{q}"))
    if not quarters:
        raise SystemExit(f"{year} 年 {through_month} 月之前未有可計算的季度")

    file_stem = str(year)
    if through_month >= 12:
        tab_label = f"{year} 年"
    else:
        tab_label = f"{year} 年 1–{through_month} 月"

    return DatasetPlan(year=year, through_month=through_month,
                       quarters=quarters, file_stem=file_stem, tab_label=tab_label)


# ─── Excel 輸出 ───────────────────────────────────────────────────────────────

def write_dataset(plan: DatasetPlan, tables: dict[str, PriceTable],
                  official: dict[int, dict],
                  matched: dict[int, tuple[str, str, str]],
                  archive: dict[str, dict[str, float]],
                  out_path: Path) -> None:
    """產生資料集 Excel：官方曆年回報 + 各季當季回報 + 累積回報。"""
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font
    except ImportError:
        raise SystemExit("缺少 openpyxl 套件")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"

    # 需要的價格表：各季底 + Q1 基準（上一年 12 月）
    needed: dict[str, PriceTable] = dict(tables)
    prev_dec_key = f"{plan.year - 1}-12"
    if prev_dec_key not in needed:
        raise SystemExit(f"缺少 {prev_dec_key} 價格檔（計算 Q1 基準與累積回報需要）")

    # 年份欄：官方表近 5 個曆年 + 歸檔中的更早年份，確保歷年對比完整
    fresh_years = {y for info in official.values() for y in info["calendar"]}
    archived_years = {int(y) for v in archive.values() for y in v}
    cal_years = sorted((fresh_years | archived_years) & set(
        range(BASE_YEAR, plan.year + 1)))
    if not cal_years:
        cal_years = list(range(BASE_YEAR, plan.year))

    # ── 表頭 ──
    header = ["計劃", "成分基金", "受託人", "基金類別", "推出日期",
              "基金規模\n(百萬港元)", "風險級別", "最近期基金\n開支比率(%)"]
    for y in cal_years:
        header.append(f"曆年回報 (%)\n-  {y}")
    # 本年未足年時，另加 YTD 欄（前端 parser 以此辨識當年的部分年度值）
    if plan.through_month < 12:
        header.append(f"1-{plan.through_month}月回報 (%)\n-  {plan.year}")
    for q in plan.quarters:
        suffix = ""
        if q.quarter == 4 and plan.through_month < 12:
            suffix = f" (截到{plan.through_month}月)"
        # 欄名格式須與前端 parser 一致：「季度回報 (%) - 2026-Q1」
        header.append(f"季度回報 (%) - {q.year}-Q{q.quarter}{suffix}")
    header.append(f"累積回報 (%) - {plan.year}-Q1-Q{len(plan.quarters)}")
    ws.append(header)

    bold = Font(bold=True)
    for c in range(1, len(header) + 1):
        cell = ws.cell(1, c)
        cell.font = bold
        cell.alignment = Alignment(wrap_text=True, vertical="center",
                                   horizontal="center")

    # ── 資料列 ──
    # 以官方表為主軸（它有元數據與曆年回報），補上價格可計算的季度回報
    rows: list[list] = []
    for row_no, info in official.items():
        key = matched.get(row_no)
        if key is None:
            continue

        def price(month_key: str) -> float | None:
            tbl = needed.get(month_key)
            return tbl.get(key) if tbl else None

        # 季度當季回報
        quarter_vals: list[float | None] = []
        for q in plan.quarters:
            end_key = f"{q.year}-{q.end_month:02d}"
            if q.quarter == 4 and plan.through_month < 12:
                end_key = f"{q.year}-{plan.through_month:02d}"
            base_key = f"{q.year - 1}-12" if q.quarter == 1 else f"{q.year}-{q.base_month:02d}"
            quarter_vals.append(pct(price(end_key), price(base_key)))

        # 累積回報：最新月 ÷ 上一年 12 月
        cum = pct(price(f"{plan.year}-{plan.through_month:02d}"),
                   price(prev_dec_key))

        # 曆年回報：官方表優先（最新），舊年份由歸檔補回
        ak = archive_key(info["scheme"], info["fund"])
        archived = archive.get(ak, {})
        cal_vals = []
        for y in cal_years:
            fresh = info["calendar"].get(y)
            if fresh is not None:
                cal_vals.append(fresh)
            else:
                cal_vals.append(archived.get(str(y)))

        # 本年 YTD（1 月 → 最新月），僅未足年時輸出
        ytd_val: float | None = None
        if plan.through_month < 12:
            jan_key = f"{plan.year}-01"
            ytd_val = pct(price(f"{plan.year}-{plan.through_month:02d}"),
                          price(jan_key))

        row = [
            info.get("scheme_cn") or info["scheme"],       # 計劃（中文）
            info.get("fund_cn") or info["fund"],            # 成分基金（中文）
            info.get("trustee_cn") or info.get("trustee"),  # 受託人
            info.get("fundType_cn") or info.get("fundType"),# 基金類別
            info.get("launchDate"),                         # 推出日期
            info.get("fundSizeMillion"),                    # 基金規模
            info.get("riskLevel"),                          # 風險級別
            info.get("fer"),                                # 開支比率
            *cal_vals,
        ]
        if plan.through_month < 12:
            row.append(ytd_val)
        row.extend(quarter_vals)
        row.append(cum)
        rows.append(row)

    for row in rows:
        ws.append(row)

    # 欄寬
    widths = [26, 30, 20, 34, 12, 16, 10, 16]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    for i in range(9, len(header) + 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = 15

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    log(f"已寫入 {out_path}（{len(rows)} 列 × {len(header)} 欄）")


# ─── 網站整合 ─────────────────────────────────────────────────────────────────

def update_builtin_datasets(plan: DatasetPlan, *, dry_run: bool) -> None:
    """在 src/lib/builtin-datasets.ts 註冊／更新新資料集。

    每年一個 tab（id = 年份）。若同一年度先前用過舊式 id
    （例如 "2026-01-11"），一併移除，避免堆疊重複 tab。
    """
    path = REPO_ROOT / "src" / "lib" / "builtin-datasets.ts"
    text = path.read_text(encoding="utf-8")

    entry = f"""  {{
    id: "{plan.file_stem}",
    label: "{plan.tab_label}",
    fileName: "{plan.file_stem}.xlsx",
    url: "/data/{plan.file_stem}.xlsx",
    note: "曆年回報取自積金局官方 Fund Information Table；每季當季回報＝季尾價格 ÷ 上季尾價格 − 1；累積回報＝最新月價格 ÷ 上一年 12 月價格 − 1。",
    defaultView: "quarterly",
  }},
"""

    # 移除同 id 的舊 entry（冪等）
    pattern = re.compile(
        r"\n  \{\n    id: \"" + re.escape(plan.file_stem) + r"\",.*?\n  \},\n",
        re.S)
    text = pattern.sub("\n", text)

    # 移除同一年度的舊式 id（年份開頭且含月份，例如 "2026-01-11"）
    legacy = re.compile(
        r"\n  \{\n    id: \"" + re.escape(str(plan.year)) + r"-\d{2}-\d{2}\",.*?\n  \},\n",
        re.S)
    text, n_legacy = legacy.subn("\n", text)
    if n_legacy:
        log(f"已移除 {n_legacy} 個同一年度的舊式資料集 entry")

    marker = "];"
    idx = text.index(marker)
    new_text = text[:idx] + entry + text[idx:]

    if dry_run:
        log(f"[dry-run] 將更新 {path}")
        return
    path.write_text(new_text, encoding="utf-8")
    log(f"已更新 {path}")


def update_partial_year_suffix(plan: DatasetPlan, *, dry_run: bool) -> None:
    """讓 returns.ts 的部分年度標註跟隨最新資料，而非硬編碼。"""
    path = REPO_ROOT / "src" / "lib" / "returns.ts"
    text = path.read_text(encoding="utf-8")

    suffix = "" if plan.through_month >= 12 else f"(1-{plan.through_month}月)"
    new_line = f'const PARTIAL_YEAR_SUFFIX: Record<number, string> = ' \
               f'{{ {plan.year}: "{suffix}" }};'

    text, n = re.subn(
        r"const PARTIAL_YEAR_SUFFIX: Record<number, string> = \{[^}]*\};",
        new_line, text)
    if n == 0:
        log("returns.ts：找不到 PARTIAL_YEAR_SUFFIX，未修改")
        return

    # 季度 label 的年份亦由硬編碼改為動態
    text, n2 = re.subn(r'label: `2026 Q\$\{qNum\}\$\{suffix\}`,',
                        'label: `${year} Q${qNum}${suffix}`,', text)

    if dry_run:
        log(f"[dry-run] 將更新 {path}")
        return
    path.write_text(text, encoding="utf-8")
    log(f"已更新 {path}（年度後綴 → {suffix or '（全年）'}，季度 label 動態化：{bool(n2)}）")


def update_annual_comparison(full_year: int, official: dict[int, dict],
                             matched: dict[int, tuple[str, str, str]],
                             archive: dict[str, dict[str, float]], *,
                             dry_run: bool) -> None:
    """跨年時把「原本」年度對比 tab 的曆年回報由 2021–2025 滾動至 2021–{full_year}。

    僅在 full_year > 2025（即 2026-12 或更新的完整年已發佈）時執行，
    現階段（最新 2026-11）不會更動原本 tab。
    """
    if full_year <= 2025:
        log(f"原本年度對比 tab 維持 2021–2025（尚未有 2026 全年數據）")
        return

    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font
    except ImportError:
        raise SystemExit("缺少 openpyxl 套件")

    # 與現有 original-2021-2025.xlsx 同格式：8 個元數據欄 + 曆年回報（降序）
    years = list(range(full_year, BASE_YEAR - 1, -1))
    header = ["計劃", "成分基金", "受託人", "基金類別", "推出日期",
              "基金規模\n(百萬港元)", "風險級別", "最近期基金\n開支比率(%)"]
    header += [f"曆年回報 (%)\n-  {y}" for y in years]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(header)
    bold = Font(bold=True)
    for c in range(1, len(header) + 1):
        cell = ws.cell(1, c)
        cell.font = bold
        cell.alignment = Alignment(wrap_text=True, vertical="center",
                                   horizontal="center")

    rows = 0
    for row_no, info in official.items():
        if row_no not in matched:
            continue
        ak = archive_key(info["scheme"], info["fund"])
        archived = archive.get(ak, {})
        cal_vals = []
        for y in years:
            v = info["calendar"].get(y)
            if v is None:
                v = archived.get(str(y))
            cal_vals.append(v)
        ws.append([
            info.get("scheme_cn") or info["scheme"],
            info.get("fund_cn") or info["fund"],
            info.get("trustee_cn") or info.get("trustee"),
            info.get("fundType_cn") or info.get("fundType"),
            info.get("launchDate"),
            info.get("fundSizeMillion"),
            info.get("riskLevel"),
            info.get("fer"),
            *cal_vals,
        ])
        rows += 1

    widths = [26, 30, 20, 34, 12, 16, 10, 16]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    for i in range(9, len(header) + 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = 15

    log(f"原本年度對比 tab 滾動至 2021–{full_year}（{rows} 列 × {len(header)} 欄）")
    if dry_run:
        return

    for folder in (DATA_DIR, PUBLIC_DATA_DIR):
        p = folder / "original-2021-2025.xlsx"
        wb.save(p)
        log(f"已更新 {p}")

    # 更新註冊表的顯示標籤與說明（id / url 保持不變以免偏好失效）
    reg = REPO_ROOT / "src" / "lib" / "builtin-datasets.ts"
    text = reg.read_text(encoding="utf-8")
    text, n = re.subn(
        r'(id: "original-2021-2025",\s*\n\s*label: ")[^"]*(")',
        rf'\g<1>原本 (2021–{full_year} 曆年回報)\g<2>', text)
    text, n2 = re.subn(
        r'(id: "original-2021-2025",.*?note: ")[^"]*(")',
        rf'\g<1>原始 Sample 資料，完整 2021–{full_year} 曆年回報。\g<2>',
        text, flags=re.S)
    if n and n2:
        reg.write_text(text, encoding="utf-8")
        log(f"已更新 {reg} 標籤 → 原本 (2021–{full_year} 曆年回報)")
    else:
        log("⚠️  原本 tab 註冊表標籤更新失敗，請手動檢查")


# ─── Git 操作 ─────────────────────────────────────────────────────────────────

def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit_and_push(plan: DatasetPlan, *, dry_run: bool) -> None:
    if dry_run:
        log("[dry-run] 跳過 commit / push")
        return
    git("add", "-A")
    status = git("status", "--porcelain")
    if not status:
        log("沒有變更，無需 commit")
        return
    git("commit", "-m",
        f"data: update MPF dataset for {plan.year} through {plan.through_month} (M{plan.through_month})")
    git("push", "origin", "HEAD")
    log("已 push 至 origin")


# ─── 主流程 ───────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="MPF 積金局季度數據更新")
    parser.add_argument("--dry-run", action="store_true", help="只檢查不寫檔")
    parser.add_argument("--year", type=int, help="指定資料年份（預設自動推斷）")
    parser.add_argument("--through", type=int, help="指定最新月份 1-12")
    parser.add_argument("--no-push", action="store_true", help="不 push")
    args = parser.parse_args()

    log("=" * 60)
    log("MPF 積金局季度數據更新")
    log("=" * 60)

    # 1. 決定資料年份與最新月份
    if args.year and args.through:
        year, through = args.year, args.through
        log(f"使用指定範圍：{year} 年 1–{through} 月")
    else:
        latest_y, latest_m = probe_latest_available()
        year = args.year or latest_y
        through = args.through or latest_m
        log(f"探測到最新已發佈月份：{latest_y}-{latest_m:02d} → 採用 {year} 年 1–{through} 月")

    # 跨年處理：當某年 12 月數據到位，該年即為完整年。
    # 「原本」年度對比 tab 的曆年回報由 2021–2025 擴展至 2021–{full_year}：
    #   2027-01-22 執行（官方已上載 2026-12）→ full_year=2026 → 2021–2026
    #   2028-01-22 執行（官方已上載 2027-12）→ full_year=2027 → 2021–2027
    full_year = year if through == 12 else year - 1

    plan = plan_dataset(year, through)
    log(f"最新完整年份：{full_year}（原本年度對比 tab 涵蓋 2021–{full_year}）")
    log(f"資料集：{plan.tab_label}（{plan.file_stem}.xlsx），季度：" +
        ", ".join(q.label for q in plan.quarters))

    # 2. 下載所需價格檔
    tables: dict[str, PriceTable] = {}

    # 上一年 12 月（Q1 基準 + 累積回報基準）
    prev_dec = fetch_price_table(year - 1, 12)
    if prev_dec is None:
        raise SystemExit(f"缺少 {year-1}-12 價格檔，無法計算季度基準")
    tables[prev_dec.month_key] = prev_dec

    # 本年 1..through 月
    for m in range(1, through + 1):
        tbl = fetch_price_table(year, m)
        if tbl is not None:
            tables[tbl.month_key] = tbl

    if f"{year}-{through:02d}" not in tables:
        raise SystemExit(f"缺少 {year}-{through:02d} 價格檔")

    # 3. 官方 Fund Information Table
    official = fetch_official_info_table()
    if not official:
        raise SystemExit("無法取得官方 Fund Information Table（曆年回報來源）")

    # 4. 匹配
    matched = match_official_to_prices(official, list(tables.values()))
    log(f"匹配：{len(matched)}/{len(official)} 隻官方基金對應到價格檔")
    if len(matched) < len(official) * 0.9:
        log("⚠️  匹配率偏低，請檢查官方表或價格檔結構是否變更")

    # 5. 載入曆年回報歸檔，並把本次官方數據寫入
    archive = load_calendar_archive()
    for row_no, info in official.items():
        if row_no not in matched:
            continue
        ak = archive_key(info["scheme"], info["fund"])
        entry = archive.setdefault(ak, {})
        for y, v in info["calendar"].items():
            if v is not None:
                entry[str(y)] = v
    if not args.dry_run:
        save_calendar_archive(archive)

    # 6. 產生 Excel
    out_path = DATA_DIR / f"{plan.file_stem}.xlsx"
    write_dataset(plan, tables, official, matched, archive, out_path)

    # 7. 同步到 public/data（網站實際讀取的位置）
    public_path = PUBLIC_DATA_DIR / f"{plan.file_stem}.xlsx"
    if not args.dry_run:
        public_path.parent.mkdir(parents=True, exist_ok=True)
        public_path.write_bytes(out_path.read_bytes())
        log(f"已同步至 {public_path}")

    # 7b. 清理同一年度的舊檔（改用年份命名後，舊的「YYYY-01-MM」不再需要）
    legacy_files = list(DATA_DIR.glob(f"{plan.year}-??-??.xlsx")) + \
        list(PUBLIC_DATA_DIR.glob(f"{plan.year}-??-??.xlsx"))
    for f in legacy_files:
        if not args.dry_run:
            f.unlink()
            log(f"已移除舊資料集檔：{f}")

    # 8. 更新網站設定
    update_builtin_datasets(plan, dry_run=args.dry_run)
    update_partial_year_suffix(plan, dry_run=args.dry_run)
    update_annual_comparison(full_year, official, matched, archive,
                             dry_run=args.dry_run)

    # 9. Commit & push
    if not args.no_push:
        commit_and_push(plan, dry_run=args.dry_run)

    log("=" * 60)
    log(f"完成：{plan.tab_label}")
    log("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
