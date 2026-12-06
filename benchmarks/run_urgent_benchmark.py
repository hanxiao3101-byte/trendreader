"""Isolated urgency classification benchmark. Never creates storage or sends notifications."""
import argparse
import hashlib
import json
import math
import os
import random
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
import yaml
from trendradar.ai.filter import AIFilter

def validate_cases(cases):
    ids = {x["id"] for x in cases}
    assert len(ids) == len(cases), "Duplicate case IDs"
    originals = {x["event_id"] for x in cases if x["expected"] is True}
    for x in cases:
        assert x["title"] and x["source"]
        if x["kind"] in {"risk", "policy", "catalyst", "borderline"}:
            assert x["reference"].startswith("https://") and x["date"]
        if x["kind"] == "duplicate":
            assert x["event_id"] in originals and x["expected_after_original"] is False

def offline_checks():
    # Real production parser with fake responses: no network, no storage.
    f = AIFilter.__new__(AIFilter)
    f.debug = False
    f.classify_system = ""
    f.classify_user = "{interests_content}\n{tags_list}\n{news_count}\n{news_list}"
    titles = [{"id": 1, "title": "fixture", "source": "fixture"}]
    tags = [{"id": 1, "tag": "fixture", "description": "fixture"}]
    results = []
    fixtures = [
        ("API exception", RuntimeError("simulated"), None),
        ("blank response", "", None),
        ("malformed JSON", "[{", None),
        ("wrong top-level type", '{"matches":[]}', None),
        ("valid empty list (control)", "[]", []),
        ("unknown news ID", '[{"id":999,"tag_id":1,"score":0.95}]', None),
        ("unknown tag ID", '[{"id":1,"tag_id":999,"score":0.95}]', None),
        ("invalid score", '[{"id":1,"tag_id":1,"score":1.5}]', None),
        ("missing score", '[{"id":1,"tag_id":1}]', None),
        ("valid positive (control)", '[{"id":1,"tag_id":1,"score":0.95}]',
         [{"news_item_id":1,"tag_id":1,"relevance_score":0.95}]),
    ]
    for name, reply, expected in fixtures:
        f.client = Mock()
        if isinstance(reply, Exception):
            f.client.chat.side_effect = reply
        else:
            f.client.chat.return_value = reply
        actual = f.classify_batch(titles, tags, "fixture")
        results.append({"name": name, "passed": actual == expected,
                        "expected": expected, "actual": actual})
    # Notification boundary only, deliberately no real dispatcher / storage.
    from trendradar.__main__ import NewsAnalyzer
    for ok, mode, name in [(False, "incremental", "failed urgent filter blocks notification"),
                           (True, "daily", "non-incremental urgent filter blocks notification")]:
        analyzer = NewsAnalyzer.__new__(NewsAnalyzer)
        analyzer.filter_method = "ai"
        analyzer.interests_file = "urgent.txt"
        analyzer._urgent_filter_ok = ok
        analyzer._has_notification_configured = Mock(side_effect=AssertionError("must not reach dispatcher"))
        actual = analyzer._send_notification_if_needed([], "test", mode)
        results.append({"name": name, "passed": actual is False and not analyzer._has_notification_configured.called})
    return results

def config_for_filter():
    raw = yaml.safe_load((ROOT / "config/config.yaml").read_text(encoding="utf-8"))
    ai = {k.upper(): v for k, v in raw["ai"].items()}
    for key in ("MODEL", "API_KEY", "API_BASE"):
        if os.environ.get("AI_" + key):
            ai[key] = os.environ["AI_" + key]
    # Deliberately require workflow-provided credentials, never use a stored config key.
    ai["API_KEY"] = os.environ.get("AI_API_KEY", "")
    if not ai["API_KEY"]:
        raise RuntimeError("AI_API_KEY missing")
    config = {k.upper(): v for k, v in raw["ai_filter"].items()}
    return ai, config

def metric(rows, threshold):
    tp = sum(x["expected"] is True and x["score"] is not None and x["score"] >= threshold for x in rows)
    fp = sum(x["expected"] is False and x["score"] is not None and x["score"] >= threshold for x in rows)
    fn = sum(x["expected"] is True for x in rows) - tp
    tn = sum(x["expected"] is False for x in rows) - fp
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None,
            "accuracy": (tp + tn) / (tp + fp + fn + tn),
            "false_positive_rate": fp / (fp + tn) if fp + tn else None,
            "rumor_false_positives": sum(x["kind"] == "rumor" and x["score"] is not None and x["score"] >= threshold for x in rows)}

def classify(f, cases, tags, interests):
    # Only title, source and opaque numerical ID go to the classifier.
    shuffled = list(cases)
    random.Random(1729).shuffle(shuffled)
    # Preserve actual production parser, but independently inspect the raw response
    # to avoid treating corrupted output as a true negative.
    original_chat = f.client.chat
    raw = []
    def capture(*args, **kwargs):
        value = original_chat(*args, **kwargs)
        raw.append(value)
        return value
    f.client.chat = capture
    try:
        output = f.classify_batch(
            [{"id": x["id"], "title": x["title"], "source": x["source"]} for x in shuffled],
            tags, interests)
    finally:
        f.client.chat = original_chat
    if output is None or len(raw) != 1:
        raise RuntimeError("Classification request failed")
    try:
        parsed = json.loads(f._extract_json(raw[0]) or "")
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Invalid classifier JSON; metrics not valid") from exc
    if not isinstance(parsed, list):
        raise RuntimeError("Classifier response is not an array")
    valid_ids = {x["id"] for x in cases}
    valid_tags = {x["id"] for x in tags}
    for item in parsed:
        if not isinstance(item, dict) or item.get("id") not in valid_ids:
            raise RuntimeError("Unknown case ID or malformed classifier item")
        candidates = [item] if "tag_id" in item else item.get("tags")
        if not isinstance(candidates, list):
            raise RuntimeError("Malformed classifier tags")
        for t in candidates:
            if not isinstance(t, dict) or t.get("tag_id") not in valid_tags:
                raise RuntimeError("Unknown tag ID")
            score = t.get("score")
            if not isinstance(score, (int, float)) or isinstance(score, bool) or not math.isfinite(score) or not 0 <= score <= 1:
                raise RuntimeError("Invalid classifier score")
    by_id = {x["news_item_id"]: x for x in output}
    tag_map = {x["id"]: x["tag"] for x in tags}
    return [{**x, "score": by_id[x["id"]]["relevance_score"] if x["id"] in by_id else None,
             "tag": tag_map[by_id[x["id"]]["tag_id"]] if x["id"] in by_id else None}
            for x in cases]

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Use real configured AI; costs API usage")
    parser.add_argument("--output", default="benchmark-result.json")
    args = parser.parse_args()
    data = json.loads((ROOT / "benchmarks/urgent_cases.json").read_text(encoding="utf-8"))
    cases = data["cases"]
    validate_cases(cases)
    result = {"dataset": data["version"], "cases": len(cases), "live": args.live,
              "offline_checks": [], "status": "incomplete"}
    out = Path(args.output)
    try:
        result["offline_checks"] = offline_checks()
        for c in result["offline_checks"]:
            print(("PASS" if c["passed"] else "FAIL") + " | " + c["name"])
        if args.live and not all(x["passed"] for x in result["offline_checks"]):
            raise RuntimeError("Offline safety checks failed; live API calls skipped")
        if args.live:
            ai, config = config_for_filter()
            threshold = float(config["MIN_SCORE"])
            f = AIFilter(ai, config, lambda: datetime.now(ZoneInfo("America/New_York")), debug=False)
            interests = f.load_interests_content("urgent.txt")
            if not interests:
                raise RuntimeError("urgent.txt unavailable")
            result["model"] = ai["MODEL"]
            result["threshold"] = threshold
            result["interests_sha256"] = hashlib.sha256(interests.encode()).hexdigest()
            tags = f.extract_tags(interests)
            if not tags:
                raise RuntimeError("Tag extraction failed")
            tags = [{"id": i + 1, **t} for i, t in enumerate(tags)]
            result["tags"] = tags
            primary = [x for x in cases if x["kind"] != "duplicate"]
            duplicates = [x for x in cases if x["kind"] == "duplicate"]
            # Match production batch size; shuffle before splitting to mix controls.
            random.Random(1729).shuffle(primary)
            size = max(1, int(config.get("BATCH_SIZE", 200)))
            interval = max(0, int(config.get("BATCH_INTERVAL", 2)))
            rows = []
            for i in range(0, len(primary), size):
                if i:
                    time.sleep(interval)
                rows.extend(classify(f, primary[i:i + size], tags, interests))
            time.sleep(interval)
            duplicate_rows = []
            for i in range(0, len(duplicates), size):
                if i:
                    time.sleep(interval)
                duplicate_rows.extend(classify(f, duplicates[i:i + size], tags, interests))
            result["rows"] = rows + duplicate_rows
            result["metrics"] = {str(t): metric(rows, t) for t in sorted({.7, .8, .9, .95, threshold})}
            result["duplicate_candidates"] = sum(x["score"] is not None and x["score"] >= threshold for x in duplicate_rows)
            result["duplicate_note"] = "Classifier-only diagnostic; production event-level deduplication is NOT tested."
            result["live_gate"] = (lambda m: m["precision"] is not None and m["precision"] >= .9
                                   and m["recall"] is not None and m["recall"] >= .9
                                   and m["false_positive_rate"] <= .05 and m["rumor_false_positives"] == 0)(metric(rows, threshold))
            for x in rows:
                predicted = x["score"] is not None and x["score"] >= threshold
                if x["expected"] is not None and predicted != x["expected"]:
                    print(f"MISS | {x['id']} | expected={x['expected']} | score={x['score']} | {x['title']}")
            print(json.dumps(result["metrics"], ensure_ascii=False, indent=2))
            # Replay actual problematic headlines against the same second-stage
            # preselection logic. Never interpret this as fact verification.
            from trendradar.ai.urgent_review import _preselect
            from datetime import timezone
            replay = json.loads((ROOT / "benchmarks/urgent_real_alerts.json").read_text(encoding="utf-8"))["cases"]
            replay_now = datetime(2026, 12, 6, 8, 30, tzinfo=timezone.utc)
            replay_rows = [{"id": x["id"], "title": x["title"], "source": "reported news feed"} for x in replay]
            selected = _preselect(f.client, replay_rows, replay_now)
            selected_ids = {x["id"] for x in selected}
            allowed = {x["id"] for x in replay if x["expected_precheck"] == "verify"}
            false_selected = sorted(selected_ids - allowed)
            # A clearly material filing-delay allegation should be investigated,
            # not asserted as true. Other potential cases can be conservatively held.
            replay_pass = not false_selected and 2 in selected_ids
            result["real_alert_precheck"] = {"selected_ids": sorted(selected_ids),
                "false_selected_ids": false_selected, "passed": replay_pass,
                "note": "Headline triage only; actual event dates and evidence not verified."}
            print("Real-alert precheck:", json.dumps(result["real_alert_precheck"], ensure_ascii=False))
            result["live_gate"] = result["live_gate"] and replay_pass
        result["status"] = "pass" if all(x["passed"] for x in result["offline_checks"]) and (not args.live or result["live_gate"]) else "fail"
    except Exception as exc:
        result["status"] = "error"
        result["error_type"] = type(exc).__name__
        print("Benchmark failed; metrics may be incomplete. Error type:", type(exc).__name__)
    finally:
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Report:", out, "|", result["status"])
    return 0 if result["status"] == "pass" else 1

if __name__ == "__main__":
    raise SystemExit(main())
