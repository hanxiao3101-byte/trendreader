# coding=utf-8
"""Unified trusted media & official source registry.

Used by both web search filtering (morning brief) and urgent alert evidence review.
"""

from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple
from urllib.parse import urlparse

import yaml

DEFAULT_OFFICIAL: Tuple[str, ...] = (
    "sec.gov", "federalreserve.gov", "bls.gov", "bea.gov", "census.gov",
    "treasury.gov", "whitehouse.gov", "congress.gov", "house.gov", "senate.gov",
    "justice.gov", "bis.gov", "commerce.gov", "ustr.gov", "ftc.gov",
    "fdic.gov", "cisa.gov", "nist.gov", "fda.gov", "faa.gov",
    "nvidia.com", "micron.com", "amd.com", "tsmc.com", "broadcom.com",
    "oracle.com", "abc.xyz", "blog.google", "openai.com", "anthropic.com",
    "microsoft.com", "apple.com", "aboutamazon.com", "amazon.com",
    "investor.fb.com", "meta.com", "rocketlabusa.com", "spacex.com",
    "fortinet.com", "cisco.com", "skhynix.com", "samsung.com",
)

DEFAULT_MEDIA: Tuple[str, ...] = (
    "reuters.com", "bloomberg.com", "wsj.com", "ft.com", "cnbc.com",
    "apnews.com", "barrons.com", "marketwatch.com", "axios.com",
    "theinformation.com", "nytimes.com", "washingtonpost.com", "economist.com",
    "techcrunch.com", "theverge.com", "semianalysis.com", "digitimes.com",
    "theguardian.com", "cnn.com", "pbs.org", "politico.com",
    "wallstreetcn.com", "cls.cn", "finance.yahoo.com",
)

DEFAULT_SOCIAL: Tuple[str, ...] = ("x.com", "twitter.com")


def _clean_domains(values: Iterable[str]) -> Tuple[str, ...]:
    out = []
    seen = set()
    for raw in values or ():
        s = str(raw or "").strip().lower().lstrip(".")
        if s.startswith("www."):
            s = s[4:]
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


@lru_cache(maxsize=4)
def load_trusted_sources(config_path: Optional[str] = None) -> Dict[str, Tuple[str, ...]]:
    """Load trusted source tiers from YAML, falling back to built-in defaults."""
    path = Path(config_path) if config_path else Path(__file__).resolve().parents[2] / "config" / "trusted_sources.yaml"
    if path.exists():
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                official = _clean_domains(data.get("official") or DEFAULT_OFFICIAL)
                media = _clean_domains(data.get("media") or DEFAULT_MEDIA)
                social = _clean_domains(data.get("social") or DEFAULT_SOCIAL)
                return {
                    "official": official,
                    "media": media,
                    "social": social,
                }
        except Exception:
            pass
    return {
        "official": DEFAULT_OFFICIAL,
        "media": DEFAULT_MEDIA,
        "social": DEFAULT_SOCIAL,
    }


def extract_https_host(url: str) -> Optional[str]:
    """Validate URL is clean HTTPS without userinfo or custom port and return host."""
    if not url or not isinstance(url, str):
        return None
    try:
        p = urlparse(url.strip())
        if p.scheme != "https" or not p.hostname or p.username or p.password or p.port not in (None, 443):
            return None
        return p.hostname.lower().rstrip(".")
    except (TypeError, ValueError):
        return None


def match_domain(url: str, domains: Iterable[str]) -> Optional[str]:
    """Return matched trusted root domain if URL host matches exact or subdomain."""
    host = extract_https_host(url)
    if not host:
        return None
    for domain in domains:
        if host == domain or host.endswith("." + domain):
            return domain
    return None


def classify_source(url: str, config_path: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Classify a URL into ('official'|'media'|'social', matched_domain) or (None, None)."""
    sources = load_trusted_sources(config_path)
    for tier in ("official", "media", "social"):
        matched = match_domain(url, sources[tier])
        if matched:
            return tier, matched
    return None, None


def is_trusted_search_url(
    url: str,
    *,
    include_social: bool = True,
    config_path: Optional[str] = None,
) -> bool:
    """Return True if URL belongs to the trusted news registry."""
    tier, _ = classify_source(url, config_path=config_path)
    if tier in ("official", "media"):
        return True
    return include_social and tier == "social"
