"""No live API calls; verify schedule, batch recovery, dedup, evidence and notification boundary."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import yaml

from trendradar.__main__ import NewsAnalyzer
from trendradar.ai.filter import AIFilter
from trendradar.ai.filter_pipeline import AIFilterPipeline
from trendradar.ai.urgent_review import (
    MAX_INPUT,
    _publisher,
    _recent,
    _recent_search_date,
    review_groups,
)
from trendradar.core.loader import load_config
from trendradar.core.scheduler import Scheduler
from trendradar.notification.splitter import split_content_into_batches
from trendradar.report.formatter import format_title_for_platform
from trendradar.report.generator import prepare_report_data
from trendradar.storage.base import NewsData, NewsItem
from trendradar.storage.local import LocalStorageBackend

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)
DATE = "2026-12-06"
URL = "https://www.sec.gov/Archives/filing-test"
QUOTE = "On December 6, 2026, the company filed a notice of a material financial reporting delay."
BODY = QUOTE + " The filing describes a significant internal control issue and material impact on reporting."
GROUP = [{"word": "financial", "count": 1, "titles": [{"title": "Material filing delay", "source_name": "test"}]}]


def fake():
    client = Mock()
    client.chat.side_effect = [
        json.dumps([{"id": 1, "query": "company filing delay"}]),
        json.dumps({"level": "P0", "event_date": DATE, "evidence": [{"id": 1, "quote": QUOTE}]}),
    ]
    provider = Mock()
    provider.search.return_value = [SimpleNamespace(url=URL, published_at=DATE, title="Filing")]
    provider.fetch.return_value = SimpleNamespace(url=URL, title="Filing", content=BODY)
    return client, provider


class UrgentReviewTests(unittest.TestCase):
    def test_valid_official_evidence(self):
        c, p = fake()
        a, b = review_groups({}, GROUP, [], client=c, provider=p, now=NOW)
        self.assertEqual(a[0]["count"], 1)
        self.assertEqual(a[0]["titles"][0]["url"], URL)
        self.assertFalse(b)

    def test_no_evidence(self):
        c, p = fake()
        p.search.return_value = []
        self.assertEqual(review_groups({}, GROUP, [], client=c, provider=p, now=NOW), ([], []))

    def test_old_evidence(self):
        c, p = fake()
        p.search.return_value[0].published_at = "2026-12-04"
        self.assertEqual(review_groups({}, GROUP, [], client=c, provider=p, now=NOW), ([], []))
        p.fetch.assert_not_called()

    def test_forged_quote(self):
        c, p = fake()
        p.fetch.return_value.content = "unrelated content " * 20
        self.assertEqual(review_groups({}, GROUP, [], client=c, provider=p, now=NOW), ([], []))

    def test_untrusted_domains(self):
        self.assertIsNone(_publisher("https://sec.gov.example.com/a"))
        self.assertIsNone(_publisher("https://sec.gov@example.com/a"))
        self.assertIsNone(_publisher("http://sec.gov/a"))
        self.assertEqual(_publisher("https://nvidianews.nvidia.com/news/test"), "nvidia.com")
        self.assertEqual(_publisher("https://www.bea.gov/news/2026/gdp"), "bea.gov")

    def test_one_media_not_enough(self):
        c, p = fake()
        url = "https://www.reuters.com/test"
        p.search.return_value[0].url = url
        p.fetch.return_value.url = url
        self.assertEqual(review_groups({}, GROUP, [], client=c, provider=p, now=NOW), ([], []))

    def test_old_event_new_article(self):
        c, p = fake()
        c.chat.side_effect = [
            json.dumps([{"id": 1, "query": "test"}]),
            json.dumps({"level": "P0", "event_date": "2026-12-04", "evidence": [{"id": 1, "quote": QUOTE}]}),
        ]
        self.assertEqual(review_groups({}, GROUP, [], client=c, provider=p, now=NOW), ([], []))

    def test_malformed_preselection(self):
        c, p = fake()
        c.chat.side_effect = ["not JSON"]
        with self.assertRaises(ValueError):
            review_groups({}, GROUP, [], client=c, provider=p, now=NOW)

    def test_real_alerts_without_evidence_all_silent(self):
        path = ROOT / "benchmarks" / "urgent_real_alerts.json"
        cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
        self.assertEqual(len(cases), 15)
        group = [{
            "word": "replay",
            "count": len(cases),
            "titles": [{"title": x["title"], "source_name": "reported feed"} for x in cases],
        }]
        c, p = fake()
        c.chat.side_effect = [json.dumps([
            {"id": x["id"], "query": "test query"}
            for x in cases if x["expected_precheck"] == "verify"
        ])]
        p.search.return_value = []
        self.assertEqual(review_groups({}, group, [], client=c, provider=p, now=NOW), ([], []))
        p.fetch.assert_not_called()

    def test_second_gate_blocks_notification(self):
        a = NewsAnalyzer.__new__(NewsAnalyzer)
        a.filter_method = "ai"
        a.interests_file = "urgent.txt"
        a._urgent_filter_ok = True
        a._urgent_review_ok = False
        a._has_notification_configured = Mock(side_effect=AssertionError("must not notify"))
        self.assertFalse(a._send_notification_if_needed(GROUP, "test", "incremental"))
        a._has_notification_configured.assert_not_called()

    def test_ny_evening_date_only_freshness_boundary(self):
        # 2026-12-09 22:17 EST == 2026-12-10 03:17 UTC
        ny_night_utc = datetime(2026, 12, 10, 3, 17, tzinfo=timezone.utc)
        self.assertTrue(_recent_search_date("2026-12-09", ny_night_utc))
        self.assertTrue(_recent("2026-12-09", ny_night_utc, tz_name="America/New_York"))
        self.assertFalse(_recent_search_date("2026-12-07", ny_night_utc))
        # By 11:00 EST next day, date-only yesterday without timestamp must fail
        ny_late_morning = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)
        self.assertFalse(_recent("2026-12-09", ny_late_morning, tz_name="America/New_York"))

    def test_over_max_input_prioritizes_top_candidates(self):
        titles = [
            {"title": f"Item {i}", "source_name": "feed", "relevance_score": i / 100.0, "is_new": True}
            for i in range(MAX_INPUT + 5)
        ]
        big_group = [{"word": "macro", "count": len(titles), "titles": titles}]
        c = Mock()
        c.chat.return_value = "[]"
        p = Mock()
        self.assertEqual(review_groups({}, big_group, [], client=c, provider=p, now=NOW), ([], []))
        sent_payload = json.loads(c.chat.call_args[0][0][1]["content"])
        self.assertEqual(len(sent_payload["headlines"]), MAX_INPUT)
        self.assertEqual(sent_payload["headlines"][0]["title"], f"Item {MAX_INPUT + 4}")

    def test_morning_brief_schedule_window_and_default_urgent_push(self):
        timeline = yaml.safe_load((ROOT / "config/timeline.yaml").read_text(encoding="utf-8"))
        cfg = yaml.safe_load((ROOT / "config/config.yaml").read_text(encoding="utf-8"))
        self.assertFalse(cfg["ai_translation"]["scope"]["standalone"])
        with tempfile.TemporaryDirectory() as tmp:
            storage = LocalStorageBackend(data_dir=tmp, timezone="America/New_York")
            try:
                sched_in = Scheduler(
                    cfg["schedule"], timeline, storage,
                    lambda: datetime(2026, 12, 10, 9, 45),  # Thursday 09:45 EST
                ).resolve()
                self.assertEqual(sched_in.period_key, "morning_brief")
                self.assertTrue(sched_in.push)
                self.assertTrue(sched_in.once_push)
                self.assertEqual(sched_in.filter_method, "keyword")

                sched_after = Scheduler(
                    cfg["schedule"], timeline, storage,
                    lambda: datetime(2026, 12, 10, 10, 30),  # Thursday 10:30 EST
                ).resolve()
                self.assertIsNone(sched_after.period_key)
                self.assertTrue(sched_after.push)
                self.assertFalse(sched_after.once_push)
                self.assertEqual(sched_after.filter_method, "ai")
                self.assertEqual(sched_after.interests_file, "urgent.txt")

                sched_weekend = Scheduler(
                    cfg["schedule"], timeline, storage,
                    lambda: datetime(2026, 12, 12, 9, 0),  # Saturday 09:00 EST
                ).resolve()
                self.assertIsNone(sched_weekend.period_key)
                self.assertTrue(sched_weekend.push)
                self.assertFalse(sched_weekend.once_push)
            finally:
                storage.cleanup()

    def test_cross_day_event_dedup_persistence_and_review(self):
        url1 = "https://www.reuters.com/markets/test-event"
        url2 = "https://www.apnews.com/article/test-event"
        with tempfile.TemporaryDirectory() as tmp:
            storage = LocalStorageBackend(data_dir=tmp, timezone="America/New_York")
            try:
                storage.record_urgent_events(
                    [{
                        "event_key": "NVIDIA|10Q_FILING_DELAY|2026-12-06",
                        "entity": "NVIDIA",
                        "event_type": "10Q_FILING_DELAY",
                        "event_date": "2026-12-06",
                        "headline": "Nvidia delays 10-Q",
                        "evidence_urls": [url1, url2],
                        "ttl_hours": 72,
                    }],
                    date="2026-12-05",
                )
                recent = storage.get_recent_urgent_events(date="2026-12-06", lookback_days=3)
                self.assertEqual(len(recent), 1)
                self.assertEqual(recent[0]["entity"], "NVIDIA")

                c = Mock()
                c.chat.side_effect = [
                    json.dumps([{"id": 1, "query": "Nvidia 10-Q delay"}]),
                    json.dumps({
                        "level": "P0",
                        "event_date": "2026-12-06",
                        "entity": "NVIDIA",
                        "event_type": "10Q_FILING_DELAY",
                        "assets": "NVDA",
                        "reason": "推迟10-Q申报",
                        "impact": "不确定性上升",
                        "evidence": [{"id": 1, "quote": QUOTE}],
                    }),
                ]
                p = Mock()
                p.search.return_value = [SimpleNamespace(url=URL, published_at=DATE, title="Filing")]
                p.fetch.return_value = SimpleNamespace(url=URL, title="Filing", content=BODY)
                a, b = review_groups({}, GROUP, [], client=c, provider=p, now=NOW, recent_events=recent)
                self.assertEqual((a, b), ([], []))
            finally:
                storage.cleanup()

    def test_urgent_batch_failure_retains_items_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = LocalStorageBackend(data_dir=tmp, timezone="America/New_York")
            try:
                today_str = storage._format_date_folder()
                news_data = NewsData(
                    date=today_str,
                    crawl_time="08-00",
                    items={
                        "wallstreetcn-hot": [
                            NewsItem(title="Headline 1", source_id="wallstreetcn-hot", rank=1, url="https://example.com/1"),
                            NewsItem(title="Headline 2", source_id="wallstreetcn-hot", rank=2, url="https://example.com/2"),
                        ]
                    },
                    id_to_name={"wallstreetcn-hot": "华尔街见闻"},
                )
                storage.save_news_data(news_data)

                cfg = load_config(str(ROOT / "config/config.yaml"))
                cfg["AI_FILTER"]["BATCH_SIZE"] = 1
                cfg["AI_FILTER"]["BATCH_INTERVAL"] = 0
                cfg["RSS"]["ENABLED"] = False

                pipeline = AIFilterPipeline(cfg, storage, lambda: NOW)
                with patch.object(AIFilter, "extract_tags", return_value=[{"tag": "财务造假", "description": "desc"}]), \
                     patch.object(AIFilter, "classify_batch", side_effect=[
                         [{"news_item_id": 1, "tag_id": 1, "relevance_score": 0.9}],
                         None,
                     ]):
                    failed_res = pipeline.run(interests_file="urgent.txt", defer_analyzed_commit=True)
                    self.assertFalse(failed_res.success)
                    self.assertEqual(storage.get_analyzed_news_ids("hotlist", interests_file="urgent.txt"), set())

                with patch.object(AIFilter, "classify_batch", side_effect=[
                    [{"news_item_id": 1, "tag_id": 1, "relevance_score": 0.9}],
                    [{"news_item_id": 2, "tag_id": 1, "relevance_score": 0.85}],
                ]):
                    ok_res = pipeline.run(interests_file="urgent.txt", defer_analyzed_commit=True)
                    self.assertTrue(ok_res.success)
                    hot_stats, _, _ = pipeline.convert_to_report_data(ok_res, mode="incremental", new_titles={})
                    self.assertEqual(sum(g["count"] for g in hot_stats), 2)
            finally:
                storage.cleanup()

    def test_bark_payload_renders_all_evidence_and_strips_raw_sections(self):
        u1 = "https://www.reuters.com/business/test-p0"
        u2 = "https://www.bloomberg.com/news/articles/2026-12-06/test-p0"
        c = Mock()
        c.chat.side_effect = [
            json.dumps([{"id": 1, "query": "test p0 event"}]),
            json.dumps({
                "level": "P0",
                "event_date": "2026-12-06T07:30:00Z",
                "entity": "TESTCORP",
                "event_type": "GUIDANCE_CUT",
                "assets": "TEST / 半导体",
                "reason": "公司正式下调全年营收指引",
                "impact": "短期估值承压，关注电话会说明",
                "evidence": [
                    {"id": 1, "quote": QUOTE},
                    {"id": 2, "quote": QUOTE},
                ],
            }),
        ]
        p = Mock()
        p.search.return_value = [
            SimpleNamespace(url=u1, published_at="2026-12-06T07:35:00Z", title="Reuters report"),
            SimpleNamespace(url=u2, published_at="2026-12-06T07:40:00Z", title="Bloomberg report"),
        ]
        p.fetch.side_effect = [
            SimpleNamespace(url=u1, title="Reuters report", content=BODY),
            SimpleNamespace(url=u2, title="Bloomberg report", content=BODY),
        ]
        approved_hot, approved_rss = review_groups({}, GROUP, [], client=c, provider=p, now=NOW)
        self.assertEqual(len(approved_hot), 1)
        self.assertFalse(approved_rss)

        report_data = prepare_report_data(approved_hot, mode="incremental")
        batches = split_content_into_batches(report_data, "bark", mode="incremental")
        joined = "\n".join(batches)
        self.assertIn("【P0候选·证据复核】Material filing delay", joined)
        self.assertIn(u1, joined)
        self.assertIn(u2, joined)
        self.assertIn("TEST / 半导体", joined)
        self.assertIn("潜在影响(非投资建议)", joined)

        formatted_html = format_title_for_platform("html", report_data["stats"][0]["titles"][0])
        self.assertIn(u1, formatted_html)
        self.assertIn(u2, formatted_html)

    def test_notification_records_events_only_on_delivery_success(self):
        analyzer = NewsAnalyzer.__new__(NewsAnalyzer)
        analyzer.filter_method = "ai"
        analyzer.interests_file = "urgent.txt"
        analyzer._urgent_filter_ok = True
        analyzer._urgent_review_ok = True
        analyzer.report_mode = "incremental"
        analyzer.frequency_file = None
        analyzer._hotlist_total_count = 1
        analyzer._rss_matched_count = 0
        analyzer._rss_total_count = 0
        analyzer._rss_source_total = 0
        analyzer._rss_source_failed = 0
        analyzer._search_matched_count = 0
        analyzer._search_total_count = 0
        analyzer._search_topic_total = 0
        analyzer._search_topic_failed = 0
        analyzer._search_new_count = 0
        analyzer.update_info = None
        analyzer.proxy_url = None
        analyzer._pending_urgent_filter_result = SimpleNamespace(deferred_analyzed={"dummy": 1})

        ctx = Mock()
        ctx.config = {
            "ENABLE_NOTIFICATION": True,
            "ENABLE_CRAWLER": True,
            "SHOW_VERSION_UPDATE": False,
            "FEISHU_WEBHOOK_URL": "",
            "DINGTALK_WEBHOOK_URL": "",
            "WEWORK_WEBHOOK_URL": "",
            "TELEGRAM_BOT_TOKEN": "",
            "TELEGRAM_CHAT_ID": "",
            "EMAIL_FROM": "",
            "EMAIL_PASSWORD": "",
            "EMAIL_TO": "",
            "NTFY_SERVER_URL": "",
            "NTFY_TOPIC": "",
            "BARK_URL": "https://api.day.app/fake_key",
            "SLACK_WEBHOOK_URL": "",
            "GENERIC_WEBHOOK_URL": "",
        }
        ctx.platform_ids = ["wallstreetcn-hot"]
        ctx.prepare_report.return_value = {"stats": [], "new_titles": [], "failed_ids": [], "total_new_count": 0}
        dispatcher = Mock()
        ctx.create_notification_dispatcher.return_value = dispatcher
        analyzer.ctx = ctx

        approved_stats = [{
            "word": "financial",
            "count": 1,
            "titles": [{
                "title": "【P0候选·证据复核】Material filing delay",
                "source_name": "test",
                "review_event_record": {"event_key": "CORP|DELAY|2026-12-06"},
            }],
        }]
        schedule = SimpleNamespace(push=True, once_push=False, period_key=None, period_name=None)

        dispatcher.dispatch_all.return_value = {"bark": False}
        self.assertFalse(analyzer._send_notification_if_needed(
            approved_stats, "增量分析", "incremental",
            new_titles={"wallstreetcn-hot": {"raw": {}}},
            search_items=[{"word": "s", "count": 1, "titles": []}],
            standalone_data={"platforms": [1]},
            ai_result="raw-ai",
            schedule=schedule,
        ))
        ctx.record_urgent_events.assert_not_called()
        ctx.commit_ai_filter_analyzed.assert_not_called()
        # Ensure raw sections were stripped at notification boundary
        call_kwargs = dispatcher.dispatch_all.call_args[1]
        self.assertIsNone(call_kwargs["search_items"])
        self.assertIsNone(call_kwargs["standalone_data"])
        self.assertIsNone(call_kwargs["ai_analysis"])

        dispatcher.dispatch_all.return_value = {"bark": True}
        self.assertTrue(analyzer._send_notification_if_needed(
            approved_stats, "增量分析", "incremental", schedule=schedule
        ))
        ctx.record_urgent_events.assert_called_once_with([{"event_key": "CORP|DELAY|2026-12-06"}])
        ctx.commit_ai_filter_analyzed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
