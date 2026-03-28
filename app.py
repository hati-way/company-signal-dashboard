from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")

app = Flask(__name__, static_folder=PUBLIC_DIR, static_url_path="")

TIMEOUT = 25
USER_AGENT = os.getenv(
    "APP_USER_AGENT",
    "HatiCompanySignals/1.0 (personal dashboard; contact: user-local)"
)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})


def http_get(url: str, params: Optional[dict] = None, headers: Optional[dict] = None, stream: bool = False):
    merged = {"User-Agent": USER_AGENT}

    if "sec.gov" in url:
        merged.update({
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
            "Referer": "https://www.sec.gov/",
            "Origin": "https://www.sec.gov",
        })

    if headers:
        merged.update(headers)

    return SESSION.get(url, params=params, headers=merged, timeout=TIMEOUT, stream=stream)


def safe_float(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    if not s or s in {"-", "N/A", "None", "null"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def pct_change(curr: Optional[float], prev: Optional[float]) -> Optional[float]:
    if curr is None or prev is None or prev == 0:
        return None
    return (curr - prev) / abs(prev) * 100.0


def yoy_growth(series: List[dict], key: str) -> List[Optional[float]]:
    values = [item.get(key) for item in series]
    out: List[Optional[float]] = [None] * len(values)
    for i in range(4, len(values)):
        out[i] = pct_change(values[i], values[i - 4])
    return out


def acceleration(latest: Optional[float], prev: Optional[float]) -> Optional[float]:
    if latest is None or prev is None:
        return None
    return latest - prev


def detect_inflection(values: List[Optional[float]]) -> dict:
    clean = [v for v in values if v is not None]
    if len(clean) < 3:
        return {"signal": "insufficient", "description": "데이터 부족"}
    a, b, c = clean[-3], clean[-2], clean[-1]
    if b < a and c > b:
        return {"signal": "turn_up", "description": "최근 분기 마진 저점 통과 가능성"}
    if b > a and c < b:
        return {"signal": "turn_down", "description": "최근 분기 마진 고점 통과 가능성"}
    if b < 0 <= c:
        return {"signal": "negative_to_positive", "description": "영업이익률 흑자 전환"}
    if b > 0 >= c:
        return {"signal": "positive_to_negative", "description": "영업이익률 적자 전환"}
    return {"signal": "none", "description": "뚜렷한 전환점 없음"}


def quarter_label_from_end(dt: datetime) -> str:
    q = ((dt.month - 1) // 3) + 1
    return f"{dt.year}Q{q}"


def parse_date_any(value: str) -> Optional[datetime]:
    if not value:
        return None
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(value, fmt)
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except ValueError:
            continue
    return None


def latest_non_null(values: List[Optional[float]]) -> Optional[float]:
    for v in reversed(values):
        if v is not None:
            return v
    return None


def normalize_us_symbol(symbol: str) -> str:
    return symbol.strip().upper()


def normalize_kr_symbol(symbol: str) -> str:
    digits = re.sub(r"\D", "", symbol)
    return digits.zfill(6)


# ---------- Data providers ----------


def fetch_quote_yfinance(symbol: str, market: str) -> dict:
    yf_symbol = symbol
    if market == "KR" and not symbol.endswith(('.KS', '.KQ')):
        yf_symbol = f"{normalize_kr_symbol(symbol)}.KS"
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_symbol}"
    params = {"range": "1y", "interval": "1d", "includePrePost": "false"}
    r = http_get(url, params=params)
    r.raise_for_status()
    data = r.json()
    result = data["chart"]["result"][0]
    meta = result.get("meta", {})
    close = meta.get("regularMarketPrice")
    highs = result.get("indicators", {}).get("quote", [{}])[0].get("high", [])
    lows = result.get("indicators", {}).get("quote", [{}])[0].get("low", [])
    closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
    timestamps = result.get("timestamp", [])
    hist = []
    for ts, c in zip(timestamps, closes):
        if c is None:
            continue
        dt = datetime.utcfromtimestamp(ts)
        hist.append({"date": dt.strftime("%Y-%m-%d"), "close": c})
    hi52 = max([h for h in highs if h is not None], default=None)
    lo52 = min([l for l in lows if l is not None], default=None)
    if close is None and hist:
        close = hist[-1]["close"]
    distance = pct_change(close, hi52) if close is not None and hi52 is not None else None
    return {
        "symbol": yf_symbol,
        "provider": "Yahoo Finance",
        "current_price": close,
        "high_52w": hi52,
        "low_52w": lo52,
        "distance_from_52w_high_pct": distance,
        "history": hist[-260:],
        "currency": meta.get("currency"),
        "exchange": meta.get("exchangeName"),
        "raw": meta,
    }


def fetch_sec_ticker_map() -> dict:
    url = "https://www.sec.gov/files/company_tickers.json"
    r = http_get(url)
    r.raise_for_status()
    data = r.json()
    by_ticker = {}
    for _, item in data.items():
        by_ticker[item["ticker"].upper()] = {
            "cik": str(item["cik_str"]).zfill(10),
            "title": item["title"],
            "ticker": item["ticker"].upper(),
        }
    return by_ticker


def fetch_sec_companyfacts(symbol: str) -> Tuple[dict, dict]:
    mapping = fetch_sec_ticker_map()
    info = mapping.get(normalize_us_symbol(symbol))
    if not info:
        raise ValueError(f"SEC ticker mapping not found for {symbol}")
    cik = info["cik"]
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    r = http_get(url)
    r.raise_for_status()
    return info, r.json()


def pick_us_gaap_fact(facts: dict, candidates: List[str]) -> Tuple[Optional[str], List[dict]]:
    us_gaap = facts.get("facts", {}).get("us-gaap", {})
    for name in candidates:
        if name in us_gaap:
            units = us_gaap[name].get("units", {})
            for unit_name in ("USD", "USD/shares"):
                if unit_name in units:
                    return name, units[unit_name]
            if units:
                first_key = next(iter(units.keys()))
                return name, units[first_key]
    return None, []


def sec_extract_quarterly_series(companyfacts: dict) -> List[dict]:
    revenue_name, revenue_items = pick_us_gaap_fact(companyfacts, [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "SalesRevenueNet",
        "Revenues",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
    ])
    op_name, op_items = pick_us_gaap_fact(companyfacts, ["OperatingIncomeLoss"])
    cfo_name, cfo_items = pick_us_gaap_fact(companyfacts, ["NetCashProvidedByUsedInOperatingActivities"])

    def normalize_items(items: List[dict]) -> Dict[str, float]:
        bucket: Dict[str, List[Tuple[datetime, float]]] = defaultdict(list)
        for item in items:
            end = parse_date_any(item.get("end", ""))
            start = parse_date_any(item.get("start", ""))
            form = item.get("form", "")
            val = safe_float(item.get("val"))
            if end is None or val is None:
                continue
            if form not in {"10-Q", "10-K", "10-Q/A", "10-K/A", "20-F", "20-F/A", "6-K", "40-F"}:
                continue
            quarter_key = quarter_label_from_end(end)
            duration_days = (end - start).days if start else None
            # Prefer quarter-ish durations for flows.
            score = abs((duration_days or 90) - 90)
            # Annual reports usually cumulative. Try to keep the most quarter-like observation.
            bucket[quarter_key].append((end + timedelta(days=score * -0.0001), val))
        out = {}
        for key, entries in bucket.items():
            entries.sort(key=lambda x: x[0])
            out[key] = entries[-1][1]
        return out

    revenue = normalize_items(revenue_items)
    op_inc = normalize_items(op_items)
    cfo = normalize_items(cfo_items)

    keys = sorted(set(revenue.keys()) | set(op_inc.keys()) | set(cfo.keys()))
    series = []
    for key in keys:
        rev = revenue.get(key)
        op = op_inc.get(key)
        cf = cfo.get(key)
        margin = (op / rev * 100.0) if (op is not None and rev not in (None, 0)) else None
        cfo_margin = (cf / rev * 100.0) if (cf is not None and rev not in (None, 0)) else None
        series.append({
            "quarter": key,
            "revenue": rev,
            "operating_income": op,
            "operating_margin": margin,
            "cfo": cf,
            "cfo_margin": cfo_margin,
        })
    return series[-12:], {"revenue_fact": revenue_name, "op_fact": op_name, "cfo_fact": cfo_name}


def fetch_opendart_corp_map(api_key: str) -> Dict[str, dict]:
    url = "https://opendart.fss.or.kr/api/corpCode.xml"
    r = http_get(url, params={"crtfc_key": api_key})
    r.raise_for_status()
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    xml_name = zf.namelist()[0]
    content = zf.read(xml_name).decode("utf-8", errors="ignore")
    rows = re.findall(
        r"<list>\s*<corp_code>(.*?)</corp_code>\s*<corp_name>(.*?)</corp_name>\s*<corp_eng_name>.*?</corp_eng_name>\s*<stock_code>(.*?)</stock_code>",
        content,
        flags=re.S,
    )
    out = {}
    for corp_code, corp_name, stock_code in rows:
        stock = stock_code.strip()
        if stock:
            out[stock] = {"corp_code": corp_code.strip(), "corp_name": corp_name.strip(), "stock_code": stock}
    return out


def fetch_opendart_single_account(api_key: str, corp_code: str, year: int, reprt_code: str) -> List[dict]:
    url = "https://opendart.fss.or.kr/api/fnlttSinglAcnt.json"
    params = {
        "crtfc_key": api_key,
        "corp_code": corp_code,
        "bsns_year": str(year),
        "reprt_code": reprt_code,
    }
    r = http_get(url, params=params)
    r.raise_for_status()
    data = r.json()
    if data.get("status") not in {"000", "013"}:
        raise ValueError(data.get("message", "OpenDART error"))
    return data.get("list", [])


def _dart_pick_amount(rows: List[dict], names: List[str]) -> Optional[float]:
    candidates = []
    for row in rows:
        account_nm = row.get("account_nm", "")
        fs_nm = row.get("fs_nm", "")
        sj_nm = row.get("sj_nm", "")
        amount = safe_float(row.get("thstrm_amount"))
        if amount is None:
            continue
        text = f"{account_nm} {fs_nm} {sj_nm}"
        if any(name in text for name in names):
            candidates.append((account_nm, amount))
    priority = [
        "매출액", "영업수익", "수익(매출액)", "영업이익", "영업손익", "영업활동으로 인한 현금흐름", "영업활동현금흐름",
    ]
    for p in priority:
        for account_nm, amount in candidates:
            if p == account_nm:
                return amount
    return candidates[0][1] if candidates else None


def fetch_dart_financial_series(api_key: str, symbol: str) -> Tuple[dict, List[dict]]:
    stock = normalize_kr_symbol(symbol)
    corp_map = fetch_opendart_corp_map(api_key)
    info = corp_map.get(stock)
    if not info:
        raise ValueError(f"OpenDART corp_code not found for {stock}")
    corp_code = info["corp_code"]
    year_now = datetime.now().year
    raw = []
    reprt_map = {
        "11013": "Q1",
        "11012": "H1",
        "11014": "Q3",
        "11011": "FY",
    }
    for year in range(year_now - 4, year_now + 1):
        per = {}
        for code, label in reprt_map.items():
            rows = fetch_opendart_single_account(api_key, corp_code, year, code)
            if not rows:
                continue
            revenue = _dart_pick_amount(rows, ["매출액", "영업수익", "수익(매출액)"])
            op_income = _dart_pick_amount(rows, ["영업이익", "영업손익"])
            cfo = _dart_pick_amount(rows, ["영업활동으로 인한 현금흐름", "영업활동현금흐름", "영업활동으로인한현금흐름"])
            per[label] = {"revenue": revenue, "operating_income": op_income, "cfo": cfo}
        if not per:
            continue
        # Convert cumulative to standalone quarter numbers where possible.
        q1 = per.get("Q1")
        h1 = per.get("H1")
        q3 = per.get("Q3")
        fy = per.get("FY")
        if q1:
            raw.append({"quarter": f"{year}Q1", **q1})
        if h1:
            q2 = {
                k: (h1.get(k) - q1.get(k) if h1.get(k) is not None and q1 and q1.get(k) is not None else h1.get(k))
                for k in ["revenue", "operating_income", "cfo"]
            }
            raw.append({"quarter": f"{year}Q2", **q2})
        if q3:
            q2_ref = next((x for x in raw if x["quarter"] == f"{year}Q2"), None)
            q3_standalone = {
                k: (q3.get(k) - (q1.get(k) if q1 and q2_ref is None else (h1.get(k) if h1 else None)) if False else None)
                for k in ["revenue", "operating_income", "cfo"]
            }
            # q3 report is cumulative 9M; subtract H1.
            q3_final = {
                k: (q3.get(k) - h1.get(k) if q3.get(k) is not None and h1 and h1.get(k) is not None else q3.get(k))
                for k in ["revenue", "operating_income", "cfo"]
            }
            raw.append({"quarter": f"{year}Q3", **q3_final})
        if fy:
            q4_final = {
                k: (fy.get(k) - q3.get(k) if fy.get(k) is not None and q3 and q3.get(k) is not None else fy.get(k))
                for k in ["revenue", "operating_income", "cfo"]
            }
            raw.append({"quarter": f"{year}Q4", **q4_final})
    raw.sort(key=lambda x: x["quarter"])
    for item in raw:
        rev = item.get("revenue")
        op = item.get("operating_income")
        cfo = item.get("cfo")
        item["operating_margin"] = (op / rev * 100.0) if rev not in (None, 0) and op is not None else None
        item["cfo_margin"] = (cfo / rev * 100.0) if rev not in (None, 0) and cfo is not None else None
    return info, raw[-12:]


def fetch_dart_contract_momentum(api_key: str, corp_code: str) -> dict:
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=730)
    url = "https://opendart.fss.or.kr/api/list.json"
    params = {
        "crtfc_key": api_key,
        "corp_code": corp_code,
        "bgn_de": start_dt.strftime("%Y%m%d"),
        "end_de": end_dt.strftime("%Y%m%d"),
        "sort": "date",
        "sort_mth": "asc",
        "page_count": "100",
    }
    all_items = []
    page_no = 1
    while True:
        params["page_no"] = str(page_no)
        r = http_get(url, params=params)
        r.raise_for_status()
        data = r.json()
        if data.get("status") not in {"000", "013"}:
            raise ValueError(data.get("message", "OpenDART list error"))
        items = data.get("list", [])
        if not items:
            break
        all_items.extend(items)
        if page_no >= int(data.get("total_page", 1)):
            break
        page_no += 1
    pattern = re.compile(r"공급계약|단일판매|수주|판매공급")
    filtered = [x for x in all_items if pattern.search(x.get("report_nm", ""))]
    recent = 0
    prior = 0
    cutoff = end_dt - timedelta(days=365)
    detail = []
    for item in filtered:
        dt = parse_date_any(item.get("rcept_dt", ""))
        if not dt:
            continue
        payload = {"date": dt.strftime("%Y-%m-%d"), "report_nm": item.get("report_nm"), "rcept_no": item.get("rcept_no")}
        detail.append(payload)
        if dt >= cutoff:
            recent += 1
        else:
            prior += 1
    return {
        "mode": "filing_count_proxy",
        "recent_12m_count": recent,
        "prior_12m_count": prior,
        "growth_pct": pct_change(recent, prior),
        "details": detail[-20:],
        "description": "정확한 수주잔고가 아닌 최근 12개월 공급계약/수주 관련 공시 건수 프록시입니다.",
    }


def fetch_peer_prices(symbols: List[str], market: str) -> Dict[str, dict]:
    out = {}
    for sym in symbols:
        try:
            out[sym] = fetch_quote_yfinance(sym, market)
        except Exception:
            continue
    return out


def compute_market_share_proxy(target_symbol: str, market: str, peers: List[str], series_lookup: Dict[str, List[dict]]) -> dict:
    basket = [target_symbol] + [p for p in peers if p != target_symbol]
    available = {sym: series_lookup.get(sym, []) for sym in basket}
    last_quarters = sorted({row["quarter"] for rows in available.values() for row in rows})[-8:]
    share_points = []
    for q in last_quarters:
        revs = {}
        for sym, rows in available.items():
            row = next((r for r in rows if r["quarter"] == q), None)
            rev = row.get("revenue") if row else None
            if rev is not None:
                revs[sym] = rev
        total = sum(revs.values()) if revs else 0
        if total > 0 and target_symbol in revs:
            share_points.append({"quarter": q, "share_pct": revs[target_symbol] / total * 100.0})
    latest = share_points[-1]["share_pct"] if share_points else None
    prev = share_points[-5]["share_pct"] if len(share_points) >= 5 else None
    structural_delta = latest - prev if latest is not None and prev is not None else None
    return {
        "mode": "peer_revenue_share_proxy",
        "peer_count": len(peers),
        "points": share_points,
        "latest_share_pct": latest,
        "change_vs_4q_ago_pctp": structural_delta,
        "description": "산업 전체 점유율이 아닌 설정한 경쟁사 바스켓 대비 매출 비중 프록시입니다.",
    }


def analyze_series(series: List[dict]) -> dict:
    rev_yoy = yoy_growth(series, "revenue")
    op_margin = [row.get("operating_margin") for row in series]
    cfo_margin = [row.get("cfo_margin") for row in series]
    cfo_yoy = yoy_growth(series, "cfo")
    latest_rev_yoy = latest_non_null(rev_yoy)
    prev_rev_yoy = latest_non_null(rev_yoy[:-1]) if len(rev_yoy) > 1 else None
    latest_cfo_yoy = latest_non_null(cfo_yoy)
    prev_cfo_yoy = latest_non_null(cfo_yoy[:-1]) if len(cfo_yoy) > 1 else None
    latest_cfo_margin = latest_non_null(cfo_margin)
    prev_cfo_margin = latest_non_null(cfo_margin[:-1]) if len(cfo_margin) > 1 else None
    inflection = detect_inflection(op_margin)
    rev_acc = acceleration(latest_rev_yoy, prev_rev_yoy)
    cfo_acc = acceleration(latest_cfo_yoy, prev_cfo_yoy)
    cfo_margin_improvement = None
    if latest_cfo_margin is not None and prev_cfo_margin is not None:
        cfo_margin_improvement = latest_cfo_margin - prev_cfo_margin

    verdicts = []
    if rev_acc is not None:
        if rev_acc >= 10:
            verdicts.append("매출 성장률 가속 강함")
        elif rev_acc >= 0:
            verdicts.append("매출 성장률 개선")
        else:
            verdicts.append("매출 성장률 둔화")
    if inflection["signal"] in {"turn_up", "negative_to_positive"}:
        verdicts.append("영업이익률 전환 시그널 긍정")
    elif inflection["signal"] in {"turn_down", "positive_to_negative"}:
        verdicts.append("영업이익률 전환 시그널 부정")
    if cfo_acc is not None:
        if cfo_acc >= 20:
            verdicts.append("현금흐름 개선 속도 빠름")
        elif cfo_acc >= 0:
            verdicts.append("현금흐름 개선")
        else:
            verdicts.append("현금흐름 약화")
    return {
        "series": series,
        "revenue_yoy": rev_yoy,
        "revenue_acceleration_pctp": rev_acc,
        "operating_margin_inflection": inflection,
        "cfo_yoy": cfo_yoy,
        "cfo_acceleration_pctp": cfo_acc,
        "cfo_margin_change_pctp": cfo_margin_improvement,
        "verdicts": verdicts,
    }


@app.route("/")
def index():
    return send_from_directory(PUBLIC_DIR, "index.html")


@app.route("/api/quote")
def api_quote():
    symbol = request.args.get("symbol", "").strip()
    market = request.args.get("market", "US").upper()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400
    try:
        return jsonify(fetch_quote_yfinance(symbol, market))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/analyze")
def api_analyze():
    symbol = request.args.get("symbol", "").strip()
    market = request.args.get("market", "US").upper()
    peers_raw = request.args.get("peers", "").strip()
    peers = [x.strip().upper() for x in peers_raw.split(",") if x.strip()]
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400

    try:
        quote = fetch_quote_yfinance(symbol, market)
        if market == "US":
            company_info, companyfacts = fetch_sec_companyfacts(symbol)
            series, fact_meta = sec_extract_quarterly_series(companyfacts)
            company_meta = {
                "name": company_info.get("title"),
                "symbol": company_info.get("ticker"),
                "market": "US",
                "sec_cik": company_info.get("cik"),
                **fact_meta,
            }
            backlog = {
                "mode": "unsupported_exact_auto",
                "description": "미국 상장사의 정확한 수주잔고는 표준화된 공시 항목이 아니어서 자동 범용 추출이 어렵습니다.",
            }
        elif market == "KR":
            api_key = os.getenv("OPENDART_API_KEY", "").strip()
            if not api_key:
                return jsonify({"error": "OPENDART_API_KEY environment variable is required for KR market"}), 400
            company_info, series = fetch_dart_financial_series(api_key, symbol)
            company_meta = {
                "name": company_info.get("corp_name"),
                "symbol": company_info.get("stock_code"),
                "market": "KR",
                "corp_code": company_info.get("corp_code"),
            }
            backlog = fetch_dart_contract_momentum(api_key, company_info.get("corp_code"))
        else:
            return jsonify({"error": "market must be US or KR"}), 400

        analysis = analyze_series(series)
        series_lookup = {symbol.upper(): series}
        # Load peers automatically for market-share proxy
        for peer in peers:
            try:
                if market == "US":
                    _, cf = fetch_sec_companyfacts(peer)
                    peer_series, _ = sec_extract_quarterly_series(cf)
                else:
                    api_key = os.getenv("OPENDART_API_KEY", "").strip()
                    _, peer_series = fetch_dart_financial_series(api_key, peer)
                series_lookup[peer.upper()] = peer_series
            except Exception:
                continue
        market_share = compute_market_share_proxy(symbol.upper(), market, peers, series_lookup) if peers else {
            "mode": "disabled",
            "description": "경쟁사 티커를 넣으면 바스켓 대비 매출 점유율 프록시를 계산합니다."
        }

        return jsonify({
            "company": company_meta,
            "quote": quote,
            "analysis": analysis,
            "backlog": backlog,
            "market_share": market_share,
            "peer_symbols_loaded": [k for k in series_lookup.keys() if k != symbol.upper()],
            "notes": [
                "수주잔고와 시장점유율은 회사/산업별 표준화 수준이 낮아 일부는 프록시로 처리됩니다.",
                "US 재무는 SEC companyfacts, KR 재무는 OpenDART 주요계정 기반입니다.",
            ],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/healthz')
def healthz():
    return jsonify({"ok": True})


if __name__ == '__main__':
    port = int(os.getenv('PORT', '8000'))
    app.run(host='0.0.0.0', port=port, debug=True)
