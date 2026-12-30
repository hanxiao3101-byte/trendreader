# coding=utf-8
"""Lightweight US market overview snapshot with mobile-friendly visual formatting."""

from datetime import datetime
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from trendradar.report.helpers import html_escape

MARKET_SYMBOLS: Tuple[Tuple[str, str, str], ...] = (
    ("^GSPC", "标普500", "index"),
    ("^IXIC", "纳斯达克", "index"),
    ("^DJI", "道琼斯", "index"),
    ("ES=F", "标普期指", "future"),
    ("NQ=F", "纳指期指", "future"),
    ("^VIX", "VIX恐慌", "vix"),
    ("^TNX", "10Y美债", "yield"),
)

_YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1d"
_EASTMONEY_BATCH_URL = (
    "https://push2.eastmoney.com/api/qt/ulist.np/get"
    "?fltt=2&invt=2&fields=f2,f3,f4,f12,f14,f18&secids={secids}"
)
_EASTMONEY_KLINE_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0&end=20500101&lmt=5"
)
_SINA_VIX_URL = "https://hq.sinajs.cn/list=hf_VX"

# Yahoo symbol -> (Eastmoney secid, expected f12 code)
_EASTMONEY_MAP: Dict[str, Tuple[str, str]] = {
    "^GSPC": ("100.SPX", "SPX"),
    "^IXIC": ("100.NDX", "NDX"),
    "^DJI": ("100.DJIA", "DJIA"),
    ("ES=F"): ("103.ES00Y", "ES00Y"),
    ("NQ=F"): ("103.NQ00Y", "NQ00Y"),
    "^TNX": ("171.US10Y", "US10Y"),
}
_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def _to_float(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        if s and s != "-":
            try:
                return float(s)
            except ValueError:
                return None
    return None


def _fetch_eastmoney_kline(
    secid: str,
    *,
    session: requests.Session,
    timeout: int = 5,
) -> List[float]:
    """Fetch last 5 daily closes from Eastmoney for sparkline rendering."""
    try:
        resp = session.get(
            _EASTMONEY_KLINE_URL.format(secid=secid),
            headers={"Referer": "https://quote.eastmoney.com/"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return []
        klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
        closes: List[float] = []
        for row in klines:
            parts = str(row).split(",")
            if len(parts) >= 2:
                val = _to_float(parts[1])
                if val is not None:
                    closes.append(val)
        return closes[-5:]
    except Exception:
        return []


def _fetch_sina_vix(
    *,
    session: requests.Session,
    timeout: int = 5,
) -> Optional[Dict[str, Any]]:
    """Fetch live VIX futures quote from Sina Finance (works directly in China without VPN)."""
    try:
        resp = session.get(
            _SINA_VIX_URL,
            headers={"Referer": "https://finance.sina.com.cn/"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        match = re.search(r'hq_str_hf_VX="([^"]+)"', resp.text or "")
        if not match:
            return None
        parts = match.group(1).split(",")
        if len(parts) < 8:
            return None
        price = _to_float(parts[0])
        prev_close = _to_float(parts[7])
        if price is None:
            return None
        change = (price - prev_close) if prev_close is not None else 0.0
        change_pct = ((change / prev_close) * 100.0) if (prev_close and prev_close > 0) else 0.0
        history = [prev_close, price] if prev_close is not None else [price]
        return {
            "symbol": "^VIX",
            "label": "VIX恐慌",
            "kind": "vix",
            "price": price,
            "prev_close": prev_close,
            "change": change,
            "change_pct": change_pct,
            "history": history,
        }
    except Exception:
        return None


def _fetch_cn_fallback_quotes(
    missing_symbols: List[Tuple[str, str, str]],
    *,
    session: requests.Session,
    timeout: int = 5,
) -> Dict[str, Dict[str, Any]]:
    """Fetch missing US market quotes via VPN-free Eastmoney batch + Sina VIX fallback."""
    fetched: Dict[str, Dict[str, Any]] = {}
    em_targets = [
        (sym, label, kind, _EASTMONEY_MAP[sym][0], _EASTMONEY_MAP[sym][1])
        for sym, label, kind in missing_symbols
        if sym in _EASTMONEY_MAP
    ]
    if em_targets:
        secids = ",".join(t[3] for t in em_targets)
        try:
            resp = session.get(
                _EASTMONEY_BATCH_URL.format(secids=secids),
                headers={"Referer": "https://quote.eastmoney.com/"},
                timeout=timeout,
            )
            if resp.status_code == 200:
                diff = ((resp.json() or {}).get("data") or {}).get("diff") or []
                by_code = {str(row.get("f12") or ""): row for row in diff if isinstance(row, dict)}
                for sym, label, kind, secid, code in em_targets:
                    row = by_code.get(code)
                    if not row:
                        continue
                    price = _to_float(row.get("f2"))
                    prev_close = _to_float(row.get("f18"))
                    if price is None:
                        continue
                    change = _to_float(row.get("f4"))
                    if change is None:
                        change = (price - prev_close) if prev_close is not None else 0.0
                    change_pct = _to_float(row.get("f3"))
                    if change_pct is None:
                        change_pct = ((change / prev_close) * 100.0) if (prev_close and prev_close > 0) else 0.0
                    history = _fetch_eastmoney_kline(secid, session=session, timeout=timeout)
                    if history and abs(history[-1] - price) > 1e-6:
                        history = (history + [price])[-5:]
                    elif not history and prev_close is not None:
                        history = [prev_close, price]
                    fetched[sym] = {
                        "symbol": sym,
                        "label": label,
                        "kind": kind,
                        "price": price,
                        "prev_close": prev_close,
                        "change": change,
                        "change_pct": change_pct,
                        "history": history,
                    }
        except Exception:
            pass

    if any(sym == "^VIX" for sym, _, _ in missing_symbols):
        vix_q = _fetch_sina_vix(session=session, timeout=timeout)
        if vix_q is not None:
            fetched["^VIX"] = vix_q

    return fetched


def _fetch_symbol_quote(
    symbol: str,
    label: str,
    kind: str,
    *,
    session: requests.Session,
    timeout: int = 5,
) -> Optional[Dict[str, Any]]:
    """Fetch latest price, daily change, and 5-day closes for a single Yahoo Finance symbol."""
    url = _YAHOO_CHART_URL.format(symbol=quote(symbol, safe=""))
    resp = session.get(url, timeout=timeout)
    if resp.status_code != 200:
        return None
    payload = resp.json()
    results = ((payload or {}).get("chart") or {}).get("result") or []
    if not results:
        return None
    result = results[0] or {}
    meta = result.get("meta") or {}

    quotes = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    closes = [float(c) for c in (quotes.get("close") or []) if isinstance(c, (int, float))]

    price_raw = meta.get("regularMarketPrice")
    price = float(price_raw) if isinstance(price_raw, (int, float)) else (closes[-1] if closes else None)
    if price is None:
        return None

    prev_raw = meta.get("previousClose")
    if isinstance(prev_raw, (int, float)) and float(prev_raw) > 0:
        prev_close = float(prev_raw)
    elif len(closes) >= 2:
        prev_close = closes[-2]
    else:
        prev_close = None

    change = (price - prev_close) if prev_close is not None else 0.0
    change_pct = ((change / prev_close) * 100.0) if (prev_close and prev_close > 0) else 0.0

    history = closes[-5:]
    if history and abs(history[-1] - price) > 1e-6:
        history = (history + [price])[-5:]
    elif not history and prev_close is not None:
        history = [prev_close, price]

    return {
        "symbol": symbol,
        "label": label,
        "kind": kind,
        "price": price,
        "prev_close": prev_close,
        "change": change,
        "change_pct": change_pct,
        "history": history,
    }


def fetch_market_overview(
    *,
    proxy_url: Optional[str] = None,
    timeout: int = 5,
    get_time_func: Optional[Callable[[], datetime]] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch US market overview: Yahoo Finance primary, auto-failover to VPN-free Eastmoney/Sina."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
    )
    if proxy_url:
        session.proxies = {"http": proxy_url, "https": proxy_url}

    source_pref = (os.environ.get("MARKET_OVERVIEW_SOURCE") or "auto").strip().lower()
    by_sym: Dict[str, Dict[str, Any]] = {}
    used_source = "yahoo"

    if source_pref != "cn":
        yahoo_blocked = False
        for idx, (symbol, label, kind) in enumerate(MARKET_SYMBOLS):
            try:
                q = _fetch_symbol_quote(symbol, label, kind, session=session, timeout=timeout)
                if q is not None:
                    by_sym[symbol] = q
                elif idx == 0:
                    # First ticker failed (e.g. HTTP 403 geo-block without VPN); fast-fail to fallback
                    yahoo_blocked = True
                    break
            except Exception:
                if idx == 0:
                    yahoo_blocked = True
                    break
                continue
        if yahoo_blocked:
            by_sym.clear()

    if source_pref != "yahoo":
        missing = [spec for spec in MARKET_SYMBOLS if spec[0] not in by_sym]
        if missing:
            # Direct session for domestic fallback so dead proxy settings don't block it
            cn_session = requests.Session()
            cn_session.trust_env = False
            cn_session.headers.update(
                {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                }
            )
            fallback = _fetch_cn_fallback_quotes(missing, session=cn_session, timeout=timeout)
            if fallback:
                used_source = "eastmoney" if not by_sym else "yahoo+eastmoney"
                by_sym.update(fallback)

    items = [by_sym[sym] for sym, _, _ in MARKET_SYMBOLS if sym in by_sym]
    if not items:
        return None

    now = get_time_func() if get_time_func else datetime.now()
    return {
        "as_of": now.strftime("%m-%d %H:%M"),
        "source": used_source,
        "items": items,
    }


def render_sparkline(values: Optional[List[float]]) -> str:
    """Render a compact Unicode block sparkline for 5-day price trajectory."""
    nums = [float(v) for v in (values or []) if isinstance(v, (int, float))]
    if len(nums) < 2:
        return ""
    lo, hi = min(nums), max(nums)
    if hi - lo <= 1e-9:
        return "▄" * len(nums)
    out = []
    span = hi - lo
    max_idx = len(_SPARK_BLOCKS) - 1
    for v in nums:
        idx = int(round(((v - lo) / span) * max_idx))
        idx = max(0, min(max_idx, idx))
        out.append(_SPARK_BLOCKS[idx])
    return "".join(out)


def _render_svg_sparkline(values: Optional[List[float]], color: str) -> str:
    """Render an inline SVG mini-chart for HTML market cards."""
    nums = [float(v) for v in (values or []) if isinstance(v, (int, float))]
    if len(nums) < 2:
        return ""
    lo, hi = min(nums), max(nums)
    width, height, pad = 76.0, 20.0, 2.0
    step = (width - 2 * pad) / max(1, len(nums) - 1)
    pts = []
    for i, v in enumerate(nums):
        x = pad + i * step
        if hi - lo <= 1e-9:
            y = height / 2.0
        else:
            y = height - pad - ((v - lo) / (hi - lo)) * (height - 2 * pad)
        pts.append(f"{x:.1f},{y:.1f}")
    return (
        f'<svg class="mkt-spark" viewBox="0 0 {int(width)} {int(height)}" width="{int(width)}" height="{int(height)}" aria-hidden="true">'
        f'<polyline fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="{" ".join(pts)}" />'
        f"</svg>"
    )


def _signal_dot(item: Dict[str, Any]) -> str:
    """Traffic-light dot (green=equity tailwind, red=equity pressure, white=flat)."""
    kind = item.get("kind", "index")
    pct = float(item.get("change_pct") or 0.0)
    change = float(item.get("change") or 0.0)
    if kind == "yield":
        bp = change * 100.0
        if bp >= 2.0:
            return "🔴"
        if bp <= -2.0:
            return "🟢"
        return "⚪"
    if kind == "vix":
        if pct >= 1.5:
            return "🔴"
        if pct <= -1.5:
            return "🟢"
        return "⚪"
    if pct >= 0.15:
        return "🟢"
    if pct <= -0.15:
        return "🔴"
    return "⚪"


def _format_price_and_change(item: Dict[str, Any]) -> Tuple[str, str]:
    kind = item.get("kind", "index")
    price = float(item.get("price") or 0.0)
    change = float(item.get("change") or 0.0)
    pct = float(item.get("change_pct") or 0.0)

    if kind == "yield":
        bp = change * 100.0
        sign = "+" if bp >= 0 else ""
        return f"{price:.2f}%", f"{sign}{bp:.0f}bp"
    if kind == "vix":
        sign = "+" if pct >= 0 else ""
        return f"{price:.1f}", f"{sign}{pct:.1f}%"
    sign = "+" if pct >= 0 else ""
    return f"{price:,.0f}", f"{sign}{pct:.2f}%"


def _summarize_regime(items: List[Dict[str, Any]]) -> Tuple[str, str]:
    by_sym = {it.get("symbol"): it for it in items}
    spx = by_sym.get("^GSPC")
    ixic = by_sym.get("^IXIC")
    vix = by_sym.get("^VIX")
    parts: List[str] = []
    badge = "⚪"
    if spx and ixic:
        avg = (float(spx.get("change_pct") or 0) + float(ixic.get("change_pct") or 0)) / 2.0
        if avg >= 0.6:
            parts.append("风险偏好偏强")
            badge = "🟢"
        elif avg <= -0.6:
            parts.append("市场明显承压")
            badge = "🔴"
        else:
            parts.append("指数震荡分化")
            badge = "🟡"
    if vix:
        v = float(vix.get("price") or 0)
        if v >= 22:
            parts.append("波动偏高(VIX≥22)")
        elif v <= 15:
            parts.append("波动温和")
    return badge, " · ".join(parts)


def render_market_overview_text(
    overview: Optional[Dict[str, Any]],
    *,
    format_type: str = "bark",
) -> str:
    """Render scannable, one-row-per-ticker visual market overview with 5-day sparklines."""
    if not overview or not overview.get("items"):
        return ""
    items = overview["items"]
    indices = [it for it in items if it.get("kind") == "index"]
    macro = [it for it in items if it.get("kind") in ("future", "vix", "yield")]

    as_of = str(overview.get("as_of") or "").strip()
    badge, regime = _summarize_regime(items)

    if format_type == "plain":
        meta = " · ".join(p for p in (regime, as_of) if p)
        lines = [f"大盘总览（{meta}）" if meta else "大盘总览"]
        for it in items:
            price_s, chg_s = _format_price_and_change(it)
            lines.append(f"- {it['label']}: {price_s} ({chg_s})")
        return "\n".join(lines)

    if format_type == "slack":
        b_s, b_e = "*", "*"
    elif format_type == "telegram":
        b_s, b_e = "", ""
    else:
        b_s, b_e = "**", "**"

    meta = " · ".join(p for p in (regime, as_of) if p)
    header = f"{b_s}📊 大盘总览{b_e}（{badge} {meta}）" if meta else f"{b_s}📊 大盘总览{b_e}"
    lines = [header]

    def _row(it: Dict[str, Any]) -> str:
        dot = _signal_dot(it)
        price_s, chg_s = _format_price_and_change(it)
        spark = render_sparkline(it.get("history"))
        spark_part = f" `{spark}`" if (spark and format_type != "telegram") else (f" {spark}" if spark else "")
        price_part = f"`{price_s}`" if format_type != "telegram" else price_s
        return f"{dot} {b_s}{it['label']}{b_e}  {price_part}  {b_s}{chg_s}{b_e}{spark_part}"

    if indices:
        if format_type in ("bark", "wework", "dingtalk", "ntfy"):
            lines.append(f"> {b_s}美股指数{b_e}（含5日走势）")
        for it in indices:
            lines.append(_row(it))
    if macro:
        if format_type in ("bark", "wework", "dingtalk", "ntfy"):
            lines.append(f"> {b_s}期指与宏观{b_e}")
        for it in macro:
            lines.append(_row(it))
    return "\n".join(lines)


def render_market_overview_html(overview: Optional[Dict[str, Any]]) -> str:
    """Render compact top HTML market overview cards with inline SVG 5-day sparklines."""
    if not overview or not overview.get("items"):
        return ""
    items = overview["items"]
    badge, regime = _summarize_regime(items)
    as_of = str(overview.get("as_of") or "").strip()
    meta = " · ".join(p for p in (regime, as_of) if p)

    cards = []
    for it in items:
        pct = float(it.get("change_pct") or 0.0)
        kind = it.get("kind", "index")
        price_s, chg_s = _format_price_and_change(it)
        change = float(it.get("change") or 0.0)
        if kind == "yield":
            cls = "down" if change * 100.0 >= 2.0 else ("up" if change * 100.0 <= -2.0 else "flat")
        elif kind == "vix":
            cls = "down" if pct >= 1.5 else ("up" if pct <= -1.5 else "flat")
        else:
            cls = "up" if pct >= 0.15 else ("down" if pct <= -0.15 else "flat")
        stroke = "#16a34a" if cls == "up" else ("#dc2626" if cls == "down" else "#64748b")
        spark_svg = _render_svg_sparkline(it.get("history"), stroke)
        cards.append(
            f'<div class="mkt-chip {cls}">'
            f'<div class="mkt-label">{html_escape(str(it["label"]))}</div>'
            f'<div class="mkt-val">{html_escape(price_s)}</div>'
            f'<div class="mkt-chg">{html_escape(chg_s)}</div>'
            f"{spark_svg}"
            f"</div>"
        )

    meta_html = f'<span class="mkt-meta">{html_escape(badge + " " + meta)}</span>' if meta else ""
    return (
        '<div class="market-overview">'
        f'<div class="mkt-head"><span class="mkt-title">📊 大盘总览</span>{meta_html}</div>'
        f'<div class="mkt-grid">{"".join(cards)}</div>'
        "</div>"
    )
