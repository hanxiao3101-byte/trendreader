"""No live API calls; verify schedule, batch recovery, dedup, evidence and notification boundary."""
import json
import os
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
from trendradar.core.trusted_sources import is_trusted_search_url
from trendradar.crawler.search.base import SearchTopicConfig
from trendradar.crawler.search.fetcher import WebSearchFetcher
from trendradar.notification.splitter import split_content_into_batches
from trendradar.report.brief_dedup import dedup_and_prioritize_brief
from trendradar.report.formatter import format_title_for_platform
from trendradar.report.generator import prepare_report_data
from trendradar.report.html import render_html_content
from trendradar.storage.base import NewsData, NewsItem, SearchItem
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
        workflow = yaml.safe_load((ROOT / ".github/workflows/crawler.yml").read_text(encoding="utf-8"))
        self.assertFalse(cfg["ai_translation"]["scope"]["standalone"])
        self.assertFalse(workflow["concurrency"]["cancel-in-progress"])
        on_cfg = workflow.get("on") or workflow.get(True)
        weekday_crons = [
            item["cron"]
            for item in on_cfg["schedule"]
            if item.get("timezone") == "America/New_York" and item["cron"].endswith("1-5")
        ]
        self.assertGreaterEqual(len(weekday_crons), 4)
        with tempfile.TemporaryDirectory() as tmp:
            storage = LocalStorageBackend(data_dir=tmp, timezone="America/New_York")
            try:
                sched_early = Scheduler(
                    cfg["schedule"], timeline, storage,
                    lambda: datetime(2026, 12, 10, 7, 44),  # Thursday 07:44 EST (before window)
                ).resolve()
                self.assertIsNone(sched_early.period_key)

                for hh, mm in ((7, 45), (8, 35), (9, 19)):
                    sched_in = Scheduler(
                        cfg["schedule"], timeline, storage,
                        lambda hh=hh, mm=mm: datetime(2026, 12, 10, hh, mm),
                    ).resolve()
                    self.assertEqual(sched_in.period_key, "morning_brief")
                    self.assertTrue(sched_in.push)
                    self.assertTrue(sched_in.once_push)
                    self.assertEqual(sched_in.filter_method, "keyword")

                for hh, mm in ((9, 20), (9, 30), (9, 45)):
                    sched_after = Scheduler(
                        cfg["schedule"], timeline, storage,
                        lambda hh=hh, mm=mm: datetime(2026, 12, 10, hh, mm),  # At cutoff / market open / post-open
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

                with patch.dict(os.environ, {"TRENDRADAR_FORCE_PERIOD": "morning_brief"}):
                    sched_forced = Scheduler(
                        cfg["schedule"], timeline, storage,
                        lambda: datetime(2026, 12, 14, 15, 0),  # Outside window
                    ).resolve()
                    self.assertEqual(sched_forced.period_key, "morning_brief")
                    self.assertTrue(sched_forced.push)
                    self.assertTrue(sched_forced.search)
                    self.assertTrue(sched_forced.analyze)
                    self.assertEqual(sched_forced.filter_method, "keyword")
                    self.assertFalse(sched_forced.once_push)
                    self.assertFalse(sched_forced.once_search)
                    self.assertFalse(sched_forced.once_analyze)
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

    def test_trusted_sources_filter_and_cross_topic_dedup(self):
        self.assertTrue(is_trusted_search_url("https://www.reuters.com/world/nvidia-hearing"))
        self.assertTrue(is_trusted_search_url("https://x.com/WSJ/status/123"))
        self.assertFalse(is_trusted_search_url("https://x.com/WSJ/status/123", include_social=False))
        self.assertFalse(is_trusted_search_url("https://randomblog.example.net/rumor"))

        topics = [
            SearchTopicConfig(id="t1", name="Policy", queries=["nvidia hearing"], max_items=3),
            SearchTopicConfig(id="t2", name="Semi", queries=["nvidia chip"], max_items=3),
        ]
        ws_cfg = {
            "PROVIDER": "deepseek",
            "TRUSTED_SOURCES_ONLY": True,
            "INCLUDE_SOCIAL_SOURCES": True,
            "MAX_ITEMS_PER_TOPIC": 3,
            "FRESHNESS_DAYS": 2,
            "MIN_SCORE": 0.4,
            "MIN_AUTHORITY": -1,
            "ALLOW_UNKNOWN_AUTHORITY": True,
            "REQUEST_INTERVAL": 0,
        }
        fetcher = WebSearchFetcher(ws_cfg, topics, timezone="America/New_York")
        fake_provider = Mock()
        fake_provider.max_query_length = 128
        fake_provider.validate_config.return_value = (True, "")
        today_ny = datetime.now().strftime("%Y-%m-%d")
        fake_provider.search.side_effect = [
            [
                SearchItem(topic_id="t1", title="Random blog hype", url="https://spamblog.com/1", score=0.95, published_at=today_ny),
                SearchItem(topic_id="t1", title="Nvidia CEO testifies before House committee on AI chip tracking", url="https://www.reuters.com/tech/nvidia-house-2026", score=0.8, published_at=today_ny),
                SearchItem(topic_id="t1", title="Jensen Huang X post highlights compliance plan", url="https://x.com/nvidia/status/999", score=0.7, published_at=today_ny),
            ],
            [
                SearchItem(topic_id="t2", title="Nvidia CEO testifies before House committee on AI chip tracking", url="https://www.cnbc.com/2026/12/11/nvidia-house-tracking.html", score=0.9, published_at=today_ny),
                SearchItem(topic_id="t2", title="Micron DRAM contract prices stabilize in Q1", url="https://www.bloomberg.com/news/articles/2026-12-11/micron-dram", score=0.8, published_at=today_ny),
            ],
        ]
        with patch.object(fetcher, "_get_provider", return_value=fake_provider):
            res = fetcher.fetch_all()
        self.assertEqual([x.url for x in res.items["t1"]], [
            "https://www.reuters.com/tech/nvidia-house-2026",
            "https://x.com/nvidia/status/999",
        ])
        # Duplicate Reuters/CNBC headline across topics should be suppressed in t2
        self.assertEqual([x.url for x in res.items["t2"]], [
            "https://www.bloomberg.com/news/articles/2026-12-11/micron-dram",
        ])

    def test_brief_dedup_priority_and_market_overview_order(self):
        stats = [
            {
                "word": "普通",
                "count": 3,
                "titles": [
                    {"title": "大摩调整某股目标价", "source_name": "财联社热门", "ranks": [10], "url": "https://cls.cn/1"},
                    {"title": "Nvidia CEO testifies before Congress on AI chip export controls", "source_name": "华尔街见闻", "ranks": [3], "url": "https://wallstreetcn.com/2"},
                    {"title": "Oracle set to report earnings after the bell. Investors are nervous about capital costs", "source_name": "CNBC", "ranks": [5], "url": "https://www.cnbc.com/2026/12/14/oracle-earnings.html"},
                ],
            }
        ]
        rss = [
            {
                "word": "Policy",
                "count": 1,
                "titles": [
                    {"title": "Nvidia CEO testifies before Congress on AI chip export controls", "source_name": "CNBC", "url": "https://www.cnbc.com/2026/12/11/nvda-congress.html"},
                ],
            }
        ]
        search = [
            {
                "word": "国会听证",
                "count": 1,
                "titles": [
                    {"title": "Nvidia CEO testifies before Congress on AI chip export controls", "source_name": "congress.gov", "url": "https://www.congress.gov/hearing/nvidia-2026", "score": 0.9, "authority": 4},
                ],
            }
        ]
        d_stats, d_rss, d_search = dedup_and_prioritize_brief(stats, rss, search, max_total_items=10)
        total_kept = (
            sum(len(g["titles"]) for g in d_stats)
            + sum(len(g["titles"]) for g in d_rss)
            + sum(len(g["titles"]) for g in d_search)
        )
        # 3 copies of Nvidia Congress hearing collapse into official congress.gov + Oracle earnings + 1 routine item
        self.assertEqual(total_kept, 3)
        self.assertEqual(len(d_search), 1)
        self.assertEqual(d_search[0]["titles"][0]["url"], "https://www.congress.gov/hearing/nvidia-2026")
        self.assertEqual(len(d_rss), 0)
        # Oracle earnings must outrank analyst target price inside hotlist group
        self.assertIn("Oracle set to report earnings", d_stats[0]["titles"][0]["title"])

        market_overview = {
            "as_of": "12-11 09:30",
            "items": [
                {"symbol": "^GSPC", "label": "标普500", "kind": "index", "price": 5980.0, "change": -42.0, "change_pct": -0.70, "history": [6050.0, 6035.0, 6022.0, 6000.0, 5980.0]},
                {"symbol": "^TNX", "label": "10Y美债", "kind": "yield", "price": 4.35, "change": 0.05, "change_pct": 1.16, "history": [4.22, 4.25, 4.28, 4.30, 4.35]},
            ],
        }
        report_data = prepare_report_data(d_stats, mode="current")
        report_data["market_overview"] = market_overview
        batches = split_content_into_batches(
            report_data,
            "bark",
            mode="current",
            region_order=["ai_analysis", "web_search", "hotlist"],
            search_items=d_search,
            ai_content="**✨ AI 热点分析**\n\n**核心热点态势**\n1. [P0] 英伟达国会听证。",
        )
        self.assertGreaterEqual(len(batches), 1)
        first = batches[0]
        self.assertIn("📊 大盘总览", first)
        self.assertIn("🔴 **标普500**  `5,980`  **-0.70%** `█▇▅▃▁`", first)
        self.assertIn("🔴 **10Y美债**  `4.35%`  **+5bp** `▁▃▄▅█`", first)
        self.assertNotIn("总新闻：", first)
        self.assertLess(first.index("📊 大盘总览"), first.index("AI 热点分析"))
        self.assertLess(first.index("AI 热点分析"), first.index("congress.gov"))

        html_out = render_html_content(report_data, total_titles=2, mode="current", search_items=d_search)
        self.assertIn("class=\"market-overview\"", html_out)
        self.assertIn("class=\"mkt-spark\"", html_out)
        self.assertIn("标普500", html_out)

    def test_paywall_snippet_fallback_preserves_multi_media_requirement(self):
        u1 = "https://www.wsj.com/tech/nvidia-congress-testimony-2026"
        u2 = "https://www.bloomberg.com/news/articles/2026-12-11/nvidia-congress"
        snippet = "On December 6, 2026, Nvidia CEO testified before Congress and disclosed strict chip ownership tracking rules."
        c = Mock()
        c.chat.side_effect = [
            json.dumps([{"id": 1, "query": "Nvidia CEO Congress hearing chip tracking"}]),
            json.dumps({
                "level": "P0",
                "event_date": DATE,
                "entity": "NVIDIA",
                "event_type": "CONGRESS_COMPLIANCE",
                "assets": "NVDA",
                "reason": "国会听证披露算力追踪与合规调整",
                "impact": "算力出口与租赁合规预期重估",
                "evidence": [{"id": 1, "quote": snippet}, {"id": 2, "quote": snippet}],
            }),
        ]
        p = Mock()
        p.search.return_value = [
            SimpleNamespace(url=u1, published_at=DATE, title="WSJ report", snippet=snippet),
            SimpleNamespace(url=u2, published_at=DATE, title="Bloomberg report", snippet=snippet),
        ]
        # Simulate paywalled stub (< 120 chars) + exception on Bloomberg
        p.fetch.side_effect = [
            SimpleNamespace(url=u1, title="WSJ report", content="Subscribe to continue reading."),
            RuntimeError("HTTP 403 paywall"),
        ]
        approved_hot, _ = review_groups({}, GROUP, [], client=c, provider=p, now=NOW)
        self.assertEqual(len(approved_hot), 1)
        self.assertEqual(approved_hot[0]["titles"][0]["review_evidence"], [u1, u2])

        # Single paywalled media snippet alone must still stay silent
        c2 = Mock()
        c2.chat.side_effect = [
            json.dumps([{"id": 1, "query": "Nvidia hearing"}]),
            json.dumps({
                "level": "P0",
                "event_date": DATE,
                "entity": "NVIDIA",
                "event_type": "CONGRESS_COMPLIANCE",
                "evidence": [{"id": 1, "quote": snippet}],
            }),
        ]
        p2 = Mock()
        p2.search.return_value = [SimpleNamespace(url=u1, published_at=DATE, title="WSJ report", snippet=snippet)]
        p2.fetch.return_value = SimpleNamespace(url=u1, title="WSJ report", content="Subscribe")
        self.assertEqual(review_groups({}, GROUP, [], client=c2, provider=p2, now=NOW), ([], []))

    def test_semiconductor_weight_and_cxmt_pentagon_coverage(self):
        from trendradar.core.trusted_sources import classify_source
        from trendradar.report.brief_dedup import priority_score

        self.assertEqual(classify_source("https://www.federalregister.gov/documents/2026/12/29/cxmt")[0], "official")
        self.assertEqual(classify_source("https://www.defense.gov/News/Releases/1260h")[0], "official")
        self.assertEqual(classify_source("https://www.tomshardware.com/tech-industry/semiconductors/cxmt")[0], "media")

        cxmt_item = {
            "title": "Pentagon removes Chinese memory chipmaker CXMT from Section 1260H blacklist",
            "url": "https://www.reuters.com/world/us-pentagon-cxmt-1260h-2026",
        }
        generic_item = {
            "title": "S&P 500 edges higher as investors await year-end retail sales",
            "url": "https://www.reuters.com/markets/us-stocks-retail-2026",
        }
        self.assertGreater(
            priority_score(cxmt_item, kind="rss"),
            priority_score(generic_item, kind="rss") + 20.0,
        )

        cfg = yaml.safe_load((ROOT / "config/config.yaml").read_text(encoding="utf-8"))
        self.assertLessEqual(cfg["web_search"]["min_score"], 0.15)
        feed_ids = {f["id"] for f in cfg["rss"]["feeds"]}
        self.assertTrue({"tomshardware", "semiengineering", "eetimes"}.issubset(feed_ids))

        freq_text = (ROOT / "config/frequency_words.txt").read_text(encoding="utf-8")
        self.assertIn("CXMT", freq_text)
        self.assertIn("长鑫科技", freq_text)
        self.assertIn("1260H", freq_text)
        self.assertIn("五角大楼", freq_text)

    def test_urgent_evidence_midnight_date_and_site_fallback_and_rss_seeds(self):
        # 1. Midnight-truncated +08:00 timestamp from DeepSeek for previous US day must be accepted
        now_utc = datetime(2026, 12, 30, 10, 10, tzinfo=timezone.utc)
        self.assertTrue(_recent_search_date("2026-12-29T00:00:00+08:00", now_utc))
        self.assertFalse(_recent_search_date("2026-12-27T00:00:00+08:00", now_utc))

        # 2. When generic search returns non-whitelist portals, site: fallback + trusted RSS seeds recover 2-media verification
        wsj_url = "https://www.wsj.com/tech/google-gemini-code-stolen-2026"
        cnbc_url = "https://www.cnbc.com/2026/12/29/google-says-attacker-stole-code-of-gemini-ai-models.html"
        quote = "On December 29, 2026, Google confirmed an attacker stole source code of two Gemini AI models."
        rss_groups = [{
            "word": "AI安全",
            "count": 2,
            "titles": [
                {
                    "title": "Google Says Hackers Stole Code From Two Gemini Models",
                    "source_name": "WSJ Tech",
                    "url": wsj_url,
                    "summary": quote + " The intrusion impacted internal testing environments.",
                },
                {
                    "title": "Google says attacker stole code of Gemini AI models in cyber breach",
                    "source_name": "CNBC Top News",
                    "url": cnbc_url,
                    "summary": quote + " Security teams launched an investigation.",
                },
            ],
        }]
        c = Mock()
        c.chat.side_effect = [
            json.dumps([{"id": 1, "query": "Google Gemini code stolen cyber breach"}]),
            json.dumps({
                "level": "P0",
                "event_date": "2026-12-29",
                "entity": "GOOGLE",
                "event_type": "CYBER_BREACH",
                "assets": "GOOGL",
                "reason": "WSJ与CNBC交叉证实谷歌两款Gemini模型代码遭窃",
                "impact": "AI安全与云合规预期承压",
                "evidence": [{"id": 1, "quote": quote}, {"id": 2, "quote": quote}],
            }),
        ]
        p = Mock()
        # Simulate DeepSeek returning untrusted portals on generic query and CNBC on site: fallback
        p.search.side_effect = [
            [SimpleNamespace(url="https://www.163.com/dy/article/test.html", published_at="2026-12-30T00:00:00+08:00", title="163", snippet="")],
            [SimpleNamespace(url=cnbc_url, published_at="2026-12-29T00:00:00+08:00", title="CNBC", snippet=quote)],
            [],
        ]
        p.fetch.side_effect = [
            SimpleNamespace(url=wsj_url, title="WSJ", content="Subscribe to read"),
            SimpleNamespace(url=cnbc_url, title="CNBC", content=quote + " " + "Full CNBC report body details. " * 10),
        ]
        _, approved_rss = review_groups({}, [], rss_groups, client=c, provider=p, now=now_utc)
        self.assertEqual(len(approved_rss), 1)
        self.assertEqual(set(approved_rss[0]["titles"][0]["review_evidence"]), {wsj_url, cnbc_url})

        # 3. With hotlist-only candidate (no trusted seed URL) and untrusted generic search hits, site: fallback recovers 2 media outlets
        reuters_url = "https://www.reuters.com/technology/google-gemini-breach-2026"
        c2 = Mock()
        c2.chat.side_effect = [
            json.dumps([{"id": 1, "query": "Google Gemini code stolen cyber breach"}]),
            json.dumps({
                "level": "P0",
                "event_date": "2026-12-29",
                "entity": "GOOGLE",
                "event_type": "CYBER_BREACH",
                "assets": "GOOGL",
                "reason": "CNBC与Reuters交叉证实谷歌Gemini模型代码遭窃",
                "impact": "AI安全与云合规预期承压",
                "evidence": [{"id": 1, "quote": quote}, {"id": 2, "quote": quote}],
            }),
        ]
        p2 = Mock()
        p2.search.side_effect = [
            [SimpleNamespace(url="https://www.163.com/dy/article/test.html", published_at="2026-12-30T00:00:00+08:00", title="163", snippet="")],
            [SimpleNamespace(url=cnbc_url, published_at="2026-12-29T00:00:00+08:00", title="CNBC", snippet=quote)],
            [SimpleNamespace(url=reuters_url, published_at="2026-12-29T00:00:00+08:00", title="Reuters", snippet=quote)],
        ]
        p2.fetch.side_effect = [
            SimpleNamespace(url=cnbc_url, title="CNBC", content=quote + " " + "Full CNBC report body details. " * 10),
            SimpleNamespace(url=reuters_url, title="Reuters", content=quote + " " + "Full Reuters report body details. " * 10),
        ]
        approved_hot, _ = review_groups({}, GROUP, [], client=c2, provider=p2, now=now_utc)
        self.assertEqual(len(approved_hot), 1)
        self.assertEqual(set(approved_hot[0]["titles"][0]["review_evidence"]), {cnbc_url, reuters_url})

    def test_market_overview_auto_failover_to_cn_source_when_yahoo_blocked(self):
        from trendradar.core.market_overview import fetch_market_overview, render_market_overview_text

        fake_em_batch = Mock(status_code=200)
        fake_em_batch.json.return_value = {
            "data": {
                "diff": [
                    {"f2": 7393.4, "f3": -0.34, "f4": -25.57, "f12": "SPX", "f18": 7418.97},
                    {"f2": 24936.33, "f3": -0.61, "f4": -154.3, "f12": "NDX", "f18": 25090.63},
                    {"f2": 50455.94, "f3": -0.05, "f4": -25.98, "f12": "DJIA", "f18": 50481.92},
                    {"f2": 7453.33, "f3": -0.02, "f4": -1.67, "f12": "ES00Y", "f18": 7455.0},
                    {"f2": 28074.28, "f3": 0.19, "f4": 53.53, "f12": "NQ00Y", "f18": 28020.75},
                    {"f2": 5.0805, "f3": 0.2, "f4": 0.0102, "f12": "US10Y", "f18": 5.0703},
                ]
            }
        }
        fake_kline = Mock(status_code=200)
        fake_kline.json.return_value = {
            "data": {"klines": ["2026-12-22,7318.07", "2026-12-23,7378.44", "2026-12-24,7430.93", "2026-12-28,7418.97", "2026-12-29,7393.40"]}
        }
        fake_sina = Mock(
            status_code=200,
            text='var hq_str_hf_VX="18.155,,18.150,18.200,18.210,17.920,22:29:52,18.030,18.050,0,355,200,2026-12-30,VIX,5162";',
        )

        def fake_get(self_sess, url, **kwargs):
            if "yahoo.com" in url:
                return Mock(status_code=403)
            if "ulist.np/get" in url:
                return fake_em_batch
            if "kline/get" in url:
                return fake_kline
            if "sinajs.cn" in url:
                return fake_sina
            return Mock(status_code=404)

        with patch("requests.Session.get", new=fake_get):
            ov = fetch_market_overview(get_time_func=lambda: datetime(2026, 12, 30, 8, 30))
        self.assertIsNotNone(ov)
        self.assertEqual(ov["source"], "eastmoney")
        self.assertEqual(len(ov["items"]), 7)
        text = render_market_overview_text(ov, format_type="bark")
        self.assertIn("标普500", text)
        self.assertIn("VIX恐慌", text)
        self.assertIn("10Y美债", text)
        self.assertIn("+1bp", text)


if __name__ == "__main__":
    unittest.main()
