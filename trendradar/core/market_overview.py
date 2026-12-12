# coding=utf-8
"""Lightweight US market overview snapshot for morning briefs and HTML reports."""

from datetime import datetime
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
    ("^VIX", "VIX", "vix"),
    ("^TNX", "10Y美债", "yield"),
)

_YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1d"


def _fetch_symbol_quote(
    symbol: str,
    label: str,
    kind: str,
    *,
    session: requests.Session,
    timeout: int = 5,
) -> Optional[Dict[str, Any]]:
    """Fetch latest price and daily change for a single Yahoo Finance symbol."""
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

    return {
        "symbol": symbol,
        "label": label,
        "kind": kind,
        "price": price,
        "prev_close": prev_close,
        "change": change,
        "change_pct": change_pct,
    }


def fetch_market_overview(
    *,
    proxy_url: Optional[str] = None,
    timeout: int = 5,
    get_time_func: Optional[Callable[[], datetime]] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch a compact snapshot of US equities, futures, VIX, and 10Y Treasury yield."""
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

    items: List[Dict[str, Any]] = []
    for symbol, label, kind in MARKET_SYMBOLS:
        try:
            q = _fetch_symbol_quote(symbol, label, kind, session=session, timeout=timeout)
            if q is not None:
                items.append(q)
        except Exception:
            continue

    if not items:
        return None

    now = get_time_func() if get_time_func else datetime.now()
    return {
        "as_of": now.strftime("%m-%d %H:%M"),
        "items": items,
    }


def _format_quote_value(item: Dict[str, Any]) -> str:
    kind = item.get("kind", "index")
    price = float(item.get("price") or 0.0)
    change = float(item.get("change") or 0.0)
    pct = float(item.get("change_pct") or 0.0)

    if kind == "yield":
        bp = change * 100.0
        sign = "+" if bp >= 0 else ""
        return f"{price:.2f}%({sign}{bp:.0f}bp)"
    if kind == "vix":
        sign = "+" if pct >= 0 else ""
        return f"{price:.1f}({sign}{pct:.1f}%)"
    sign = "+" if pct >= 0 else ""
    icon = "📈" if pct > 0.15 else ("📉" if pct < -0.15 else "➖")
    return f"{price:,.0f}({icon}{sign}{pct:.2f}%)"


def _summarize_regime(items: List[Dict[str, Any]]) -> str:
    by_sym = {it.get("symbol"): it for it in items}
    spx = by_sym.get("^GSPC")
    ixic = by_sym.get("^IXIC")
    vix = by_sym.get("^VIX")
    parts: List[str] = []
    if spx and ixic:
        avg = (float(spx.get("change_pct") or 0) + float(ixic.get("change_pct") or 0)) / 2.0
        if avg >= 0.6:
            parts.append("风险偏好偏强")
        elif avg <= -0.6:
            parts.append("市场明显承压")
        else:
            parts.append("指数震荡分化")
    if vix:
        v = float(vix.get("price") or 0)
        if v >= 22:
            parts.append("波动偏高(VIX≥22)")
        elif v <= 15:
            parts.append("波动温和")
    return " · ".join(parts)


def render_market_overview_text(
    overview: Optional[Dict[str, Any]],
    *,
    format_type: str = "bark",
) -> str:
    """Render concise market snapshot for push notifications and AI prompt context."""
    if not overview or not overview.get("items"):
        return ""
    items = overview["items"]
    indices = [it for it in items if it.get("kind") == "index"]
    macro = [it for it in items if it.get("kind") in ("future", "vix", "yield")]

    if format_type == "slack":
        title = "*📊 大盘总览*"
    elif format_type == "telegram":
        title = "📊 大盘总览"
    else:
        title = "**📊 大盘总览**"

    as_of = str(overview.get("as_of") or "").strip()
    regime = _summarize_regime(items)
    meta = " · ".join(p for p in (regime, as_of) if p)
    header = f"{title}（{meta}）" if meta else title

    lines = [header]
    if indices:
        lines.append(" • 指数: " + " | ".join(f"{it['label']} {_format_quote_value(it)}" for it in indices))
    if macro:
        lines.append(" • 期指/宏观: " + " | ".join(f"{it['label']} {_format_quote_value(it)}" for it in macro))
    return "\n".join(lines)


def render_market_overview_html(overview: Optional[Dict[str, Any]]) -> str:
    """Render compact top HTML market overview strip."""
    if not overview or not overview.get("items"):
        return ""
    items = overview["items"]
    regime = _summarize_regime(items)
    as_of = str(overview.get("as_of") or "").strip()
    meta = " · ".join(p for p in (regime, as_of) if p)

    cards = []
    for it in items:
        pct = float(it.get("change_pct") or 0.0)
        kind = it.get("kind", "index")
        price = float(it.get("price") or 0.0)
        change = float(it.get("change") or 0.0)
        if kind == "yield":
            bp = change * 100.0
            val_str = f"{price:.2f}%"
            chg_str = f"{'+' if bp >= 0 else ''}{bp:.0f}bp"
            cls = "up" if bp > 0 else ("down" if bp < 0 else "flat")
        elif kind == "vix":
            val_str = f"{price:.2f}"
            chg_str = f"{'+' if pct >= 0 else ''}{pct:.2f}%"
            cls = "up" if pct > 0 else ("down" if pct < 0 else "flat")
        else:
            val_str = f"{price:,.2f}"
            chg_str = f"{'+' if pct >= 0 else ''}{pct:.2f}%"
            cls = "up" if pct > 0 else ("down" if pct < 0 else "flat")
        cards.append(
            f'<div class="mkt-chip {cls}">'
            f'<div class="mkt-label">{html_escape(str(it["label"]))}</div>'
            f'<div class="mkt-val">{html_escape(val_str)}</div>'
            f'<div class="mkt-chg">{html_escape(chg_str)}</div>'
            f'</div>'
        )

    meta_html = f'<span class="mkt-meta">{html_escape(meta)}</span>' if meta else ""
    return (
        '<div class="market-overview">'
        f'<div class="mkt-head"><span class="mkt-title">📊 大盘总览</span>{meta_html}</div>'
        f'<div class="mkt-grid">{"".join(cards)}</div>'
        '</div>'
    )
