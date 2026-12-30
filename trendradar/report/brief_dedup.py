# coding=utf-8
"""Cross-source deduplication and priority ranking for concise morning briefs."""

import re
from typing import Any, Dict, List, Optional, Set, Tuple

from trendradar.core.trusted_sources import classify_source

_STOPWORDS = {
    "the", "a", "an", "and", "or", "for", "of", "to", "in", "on", "at", "by",
    "with", "as", "is", "are", "was", "were", "be", "that", "this", "from",
    "says", "say", "said", "amid", "after", "over", "into", "about", "new",
    "latest", "update", "news", "report", "reports",
}

_CATALYST_RE = re.compile(
    r"(congress|senate|house|hearing|testif|export ban|export control|\bbis\b|"
    r"pentagon|\bdod\b|department of defense|1260h|ndaa|entity list|blacklist|delist|procurement|"
    r"sec|fomc|fed|federal reserve|cpi|ppi|nonfarm|payroll|tariff|sanction|"
    r"bankrupt|default|fraud|guidance|antitrust|acquisition|merger|"
    r"earnings|quarterly results|after the bell|profit warning|capex|capital cost|\brpo\b|"
    r"五角大楼|国防部|1260h|实体清单|采购名单|军工清单|黑名单|移出|排除|豁免|"
    r"国会|听证|证词|出口管制|禁令|制裁|监管|反垄断|破产|违约|造假|指引|"
    r"财报|业绩|营收|资本开支|资本支出|美联储|非农|cpi|关税|以租代售)",
    re.IGNORECASE,
)

_SEMICONDUCTOR_RE = re.compile(
    r"(semiconductor|chipmaker|chipmakers|wafer|foundry|lithography|\beuv\b|\bduv\b|cowos|"
    r"nvidia|nvda|英伟达|黄仁勋|jensen huang|micron|\bmu\b|美光|tsmc|\btsm\b|台积电|"
    r"\bamd\b|超威|broadcom|avgo|博通|asml|阿斯麦|intel|intc|英特尔|qualcomm|qcom|高通|"
    r"marvell|mrvl|迈威尔|\barm\b|applied materials|amat|应用材料|lam research|lrcx|泛林|kla|klac|科磊|"
    r"cxmt|changxin|长鑫|长鑫科技|ymtc|长江存储|smic|中芯国际|中芯|华虹|寒武纪|海光|"
    r"\bhbm\b|\bdram\b|\bnand\b|memory chip|sk hynix|海力士|samsung|三星|kioxia|铠侠|sandisk|wdc|"
    r"半导体|芯片|存储芯片|存储|晶圆|代工|光刻机)",
    re.IGNORECASE,
)

_WATCHLIST_RE = re.compile(
    r"(nvidia|nvda|英伟达|黄仁勋|jensen huang|oracle|orcl|甲骨文|"
    r"micron|美光|tsmc|台积电|amd|超威|broadcom|avgo|博通|asml|阿斯麦|"
    r"cxmt|长鑫|ymtc|长江存储|smic|中芯|intel|英特尔|sk hynix|海力士|samsung|三星|"
    r"hbm|dram|nand|存储|openai|anthropic|claude|deepseek|"
    r"microsoft|微软|google|alphabet|谷歌|meta|amazon|亚马逊|apple|苹果|"
    r"spacex|starlink|rocket lab|rklb|palantir|pltr|tesla|特斯拉)",
    re.IGNORECASE,
)

_LOW_PRIORITY_RE = re.compile(
    r"(^【?[早晚午]报】?|target price|price target|目标价|盘前速递|环球市场|收评|午评|here are the trades|opinion\s*\|)",
    re.IGNORECASE,
)


def extract_title_tokens(title: str) -> Set[str]:
    """Extract normalized alphanumeric and CJK bigram tokens for fuzzy dedup."""
    text = (title or "").lower()
    text = re.sub(r"https?://\S+", " ", text)
    words = {
        w for w in re.findall(r"[a-z0-9]{2,}", text)
        if w not in _STOPWORDS
    }
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", text)
    for run in cjk_runs:
        if len(run) <= 2:
            words.add(run)
        else:
            for i in range(len(run) - 1):
                words.add(run[i : i + 2])
    return words


def canonical_url_key(url: str) -> str:
    """Normalize URL without fragment/trailing slash for cross-source matching."""
    raw = (url or "").strip()
    if not raw:
        return ""
    base = raw.split("#", 1)[0].strip().rstrip("/")
    return base.lower()


def is_similar_headline(
    tokens_a: Set[str],
    tokens_b: Set[str],
    *,
    threshold: float = 0.62,
) -> bool:
    """Return True if two token sets likely describe the same news headline."""
    if not tokens_a or not tokens_b:
        return False
    inter = len(tokens_a & tokens_b)
    if inter < 3:
        return False
    smaller = min(len(tokens_a), len(tokens_b))
    union = len(tokens_a | tokens_b)
    return (inter / smaller >= 0.72) or (union > 0 and inter / union >= threshold)


def source_tier_rank(item: Dict[str, Any]) -> int:
    """Score authoritative source tier: official(4) > media(3) > hotlist(2) > social(1)."""
    url = str(item.get("mobile_url") or item.get("mobileUrl") or item.get("url") or "")
    tier, _ = classify_source(url)
    if tier == "official":
        return 4
    if tier == "media":
        return 3
    if tier == "social":
        return 1
    try:
        auth = int(item.get("authority") or 0)
    except (TypeError, ValueError):
        auth = 0
    if auth >= 3:
        return 3
    return 2


def priority_score(item: Dict[str, Any], *, kind: str = "hotlist") -> float:
    """Compute display priority so policy/regulatory/P0-P1 catalysts surface first."""
    title = str(item.get("title") or "")
    score = source_tier_rank(item) * 10.0

    if item.get("is_new"):
        score += 4.0
    if _CATALYST_RE.search(title):
        score += 12.0
    if _SEMICONDUCTOR_RE.search(title):
        score += 14.0
    if _WATCHLIST_RE.search(title):
        score += 10.0
    if _LOW_PRIORITY_RE.search(title):
        score -= 8.0

    if kind == "web_search":
        try:
            score += float(item.get("score") or 0) * 3.0
        except (TypeError, ValueError):
            pass
    elif kind == "hotlist":
        ranks = item.get("ranks") or []
        if ranks:
            try:
                best_rank = min(int(r) for r in ranks)
                score += max(0.0, (20 - best_rank) * 0.25)
            except (TypeError, ValueError):
                pass
    return score


def dedup_and_prioritize_brief(
    stats: List[Dict[str, Any]],
    rss_items: Optional[List[Dict[str, Any]]],
    search_items: Optional[List[Dict[str, Any]]],
    *,
    max_total_items: int = 18,
    max_per_group: int = 4,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deduplicate items globally across hotlist/RSS/web_search and sort by priority.

    Highest-authority and policy/catalyst headlines win cross-source collisions
    while lower-priority duplicates and tail bloat are trimmed so Bark briefs
    stay focused.
    """
    candidates: List[Tuple[float, int, str, int, int, Dict[str, Any], Dict[str, Any]]] = []
    seq = 0
    for kind, groups in (
        ("web_search", search_items or []),
        ("rss", rss_items or []),
        ("hotlist", stats or []),
    ):
        for g_idx, group in enumerate(groups):
            for i_idx, item in enumerate(group.get("titles") or []):
                if not isinstance(item, dict) or not item.get("title"):
                    continue
                p_score = priority_score(item, kind=kind)
                candidates.append((p_score, seq, kind, g_idx, i_idx, group, item))
                seq += 1

    # Highest priority score first; preserve earlier position on ties
    candidates.sort(key=lambda row: (-row[0], row[1]))

    seen_urls: Set[str] = set()
    seen_token_sets: List[Set[str]] = []
    kept_per_group: Dict[Tuple[str, int], List[Tuple[float, Dict[str, Any]]]] = {}
    total_kept = 0

    for p_score, _, kind, g_idx, _, _, item in candidates:
        if max_total_items > 0 and total_kept >= max_total_items:
            break
        u_key = canonical_url_key(
            str(item.get("mobile_url") or item.get("mobileUrl") or item.get("url") or "")
        )
        if u_key and u_key in seen_urls:
            continue
        toks = extract_title_tokens(str(item.get("title") or ""))
        if any(is_similar_headline(toks, prev) for prev in seen_token_sets):
            continue

        bucket_key = (kind, g_idx)
        bucket = kept_per_group.setdefault(bucket_key, [])
        if max_per_group > 0 and len(bucket) >= max_per_group:
            continue

        if u_key:
            seen_urls.add(u_key)
        if toks:
            seen_token_sets.append(toks)
        bucket.append((p_score, item))
        total_kept += 1

    def _rebuild(kind: str, orig_groups: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        if not orig_groups:
            return []
        rebuilt: List[Tuple[float, Dict[str, Any]]] = []
        for g_idx, orig in enumerate(orig_groups):
            entries = kept_per_group.get((kind, g_idx))
            if not entries:
                continue
            entries.sort(key=lambda x: -x[0])
            new_group = dict(orig)
            new_group["titles"] = [it for _, it in entries]
            new_group["count"] = len(new_group["titles"])
            top_score = entries[0][0]
            rebuilt.append((top_score, new_group))
        rebuilt.sort(key=lambda x: -x[0])
        return [grp for _, grp in rebuilt]

    return (
        _rebuild("hotlist", stats),
        _rebuild("rss", rss_items),
        _rebuild("web_search", search_items),
    )
