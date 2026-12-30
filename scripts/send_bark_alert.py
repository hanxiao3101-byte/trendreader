# coding=utf-8
"""Send a Bark alert using BARK_URL from .env.local without printing secrets."""

import argparse
import os
import sys
from pathlib import Path

import requests


def load_bark_url(repo_root: Path) -> str:
    env_val = os.environ.get("BARK_URL", "").strip()
    if env_val:
        return env_val.split(";")[0].strip()
    env_file = repo_root / ".env.local"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() == "BARK_URL":
                return v.strip().strip('"').strip("'").split(";")[0].strip()
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Send a Bark audit alert safely.")
    parser.add_argument("--title", required=True, help="Notification title")
    parser.add_argument("--body", required=True, help="Notification body (plain/markdown)")
    parser.add_argument("--group", default="TrendRadar复核", help="Bark group name")
    parser.add_argument("--level", default="timeSensitive", help="Bark level: active|timeSensitive|critical")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    bark_url = load_bark_url(repo_root)
    if not bark_url:
        print("ERROR: BARK_URL not configured in .env.local or environment", file=sys.stderr)
        return 2

    payload = {
        "title": args.title[:120],
        "body": args.body[:3600],
        "group": args.group,
        "level": args.level,
    }
    resp = requests.post(bark_url, json=payload, timeout=20)
    if 200 <= resp.status_code < 300:
        print(f"BARK_ALERT_SENT HTTP={resp.status_code}")
        return 0
    print(f"ERROR: Bark returned HTTP {resp.status_code}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
