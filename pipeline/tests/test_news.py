"""新聞管線離線測試：用假的 RSS、網頁與 AI 回覆，不連網、不需金鑰。

執行：python -m unittest discover -s pipeline/tests -v
對應 PRD 驗收：T42（雜訊）、T43（白名單）、T45（BMC 不合法留待處理）、T47（事件合併）、
T48（日報不覆蓋）、T49/T60（沒有金鑰或額度用完不失敗）、T52（網域不符）、5 篇上限與 45 天待處理。
"""
import json
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import collect  # noqa: E402
import news_lib  # noqa: E402
import process_news  # noqa: E402
import run_news  # noqa: E402
from llm_client import LLMUnavailable  # noqa: E402

NOW = datetime(2026, 12, 16, 6, 0, tzinfo=news_lib.TAIPEI)


class FakeResponse:
    def __init__(self, url, text, status=200):
        self.url, self.text, self.status_code, self.encoding = url, text, status, "utf-8"
        self.apparent_encoding = "utf-8"


class FakeFetcher:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url):
        if url not in self.pages:
            raise ConnectionError("no page")
        final, html = self.pages[url]
        return FakeResponse(final, html)


class FakeLLM:
    def __init__(self, answers, available=True):
        self.answers, self.available, self.calls = answers, available, []

    def generate_json(self, instruction, data, schema):
        self.calls.append(data)
        if not self.available:
            raise LLMUnavailable("LLM_API_KEY not set")
        for key, value in self.answers.items():
            if key in data:
                return value
        return {"relevant": False, "events": [], "new_terms": []}


def page(title, published, body):
    paras = "".join(f"<p>{b}</p>" for b in body for _ in range(3))  # 內文需超過 120 字
    return (f"<html><head><title>{title}</title><meta property='og:title' content='{title}'>"
            f"<meta property='article:published_time' content='{published}'></head><body>{paras}</body></html>")


LONG = "全家便利商店今天在台北宣布，將在全台門市推出新的會員集點活動，會員在門市消費可以累積點數並兌換鮮食商品。"


def fm_event(action="推出會員集點活動", obj="會員集點活動", topic="N4", bmc="Customer Relationships", facts=None):
    return {"company": news_lib.FM, "action": action, "object": obj, "event_time": "2026-12-15",
            "location": "台灣", "summary_zh": "全家宣布在全台門市推出新的會員集點活動。",
            "summary_en": "FamilyMart launched a new member points program across Taiwan.",
            "topic": topic, "related_topics": [], "topic_basis": "會員集點屬顧客關係經營", "bmc_element": bmc,
            "sentiment": "positive", "origin": "own_reporting", "activity_from": "2026-12-15", "activity_to": None,
            "facts": facts or [{"zh": "活動適用全台門市", "en": "Applies to all stores", "value": None, "unit": None,
                                "period": None, "scope": "全台門市", "is_financial": False}]}


def feed_entry(url, title, when):
    st = time.gmtime(when.timestamp())
    return {"link": url, "title": title, "summary": "", "published_parsed": st}


def payload(entries, media="ETtoday", grade="C"):
    return [({"media": media, "grade": grade, "url": "https://example.invalid/rss"}, {"entries": entries})]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.data, self.reports = self.tmp / "data", self.tmp / "reports"
        self.data.mkdir()
        self.saved = []
        for mod, name, value in [
            (news_lib, "DATA", self.data), (news_lib, "REPORTS", self.reports),
            (process_news, "PENDING", self.data / "auto_news_pending.json"),
            (process_news, "QUEUE", self.data / "collect_queue.json"),
            (collect, "QUEUE", self.data / "collect_queue.json"),
            (run_news, "DATA", self.data), (run_news, "PENDING", self.data / "auto_news_pending.json"),
            (run_news, "QUEUE", self.data / "collect_queue.json"), (run_news, "STATE", self.data / "state.json"),
            (run_news, "TRENDS", self.data / "auto_news_trends.json"), (run_news, "DA", self.data / "auto_da.json"),
            (run_news, "TERMS", self.data / "topic_term_candidates.json"),
        ]:
            self.saved.append((mod, name, getattr(mod, name)))
            setattr(mod, name, value)

    def tearDown(self):
        for mod, name, value in self.saved:
            setattr(mod, name, value)
        shutil.rmtree(self.tmp)

    def load(self, name, default=None):
        p = self.data / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


class CollectTests(Base):
    def test_classify_scope(self):
        s = news_lib.config("settings.json")
        self.assertEqual(collect.classify("全家便利商店推出新品", "", s)[0], "familymart")
        self.assertIsNone(collect.classify("全家大小一起出遊好去處", "", s))  # T42 雜訊
        scope, companies, kind = collect.classify("萊爾富展店突破 1500 家門市數創新高", "", s)
        self.assertEqual((scope, companies, kind), ("competitor", ["萊爾富"], "stores_partnerships"))
        self.assertEqual(collect.classify("統一超商推出聖誕促銷", "", s)[2], "news_marketing")


class FamilyMartJobTests(Base):
    def test_full_flow_and_merge(self):
        u1, u2 = "https://www.ettoday.net/news/1", "https://www.ettoday.net/news/2"
        t1, t2 = "全家便利商店推出會員集點活動 全台門市同步", "全家便利商店會員集點活動上路 全台門市適用"
        pages = {u1: (u1, page(t1, "2026-12-15T10:00:00+08:00", [LONG])),
                 u2: (u2, page(t2, "2026-12-15T12:00:00+08:00", [LONG]))}
        llm = FakeLLM({t1: {"relevant": True, "events": [fm_event()], "new_terms": []},
                       t2: {"relevant": True, "events": [fm_event(action="會員集點活動上路")], "new_terms": []}})
        feeds = payload([feed_entry(u1, t1, NOW - timedelta(hours=20)), feed_entry(u2, t2, NOW - timedelta(hours=18))])
        rep = run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=llm, now=NOW, feeds=feeds)
        news = self.load("auto_news.json")
        self.assertEqual(len(news), 1, "兩篇報導同一事件應合併（T47）")
        ev = news[0]
        self.assertEqual(ev["id"], "NEWS_0001")
        self.assertEqual(ev["report_count"], 2)
        self.assertEqual(ev["bmc_element"], "Customer Relationships")
        self.assertEqual(ev["facts"][0]["fact_status"], "尚未獨立證實", "同一媒體兩篇不算獨立查證")
        self.assertEqual(rep["quality"]["news_verified"], 2)
        self.assertEqual(self.load("state.json")["next_news_seq"], 2)
        self.assertTrue((self.reports / "2026-12-16_01.json").exists())
        trends = self.load("auto_news_trends.json")
        self.assertEqual(trends["quarters"][-1]["quarter"], "2026Q4")
        self.assertEqual(trends["quarters"][-1]["by_topic"]["N4"], 1)
        # 第二次執行：日報不覆蓋（T48），已收過的網址不重複處理
        first = json.loads((self.reports / "2026-12-16_01.json").read_text(encoding="utf-8"))
        later = NOW + timedelta(hours=6)
        run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=llm, now=later, feeds=feeds)
        self.assertTrue((self.reports / "2026-12-16_02.json").exists())
        self.assertEqual(len(self.load("auto_news.json")), 1)
        # 舊報告內容不變；新報告的涵蓋期間從上一次成功執行開始
        self.assertEqual(json.loads((self.reports / "2026-12-16_01.json").read_text(encoding="utf-8")), first)
        second = json.loads((self.reports / "2026-12-16_02.json").read_text(encoding="utf-8"))
        self.assertEqual(second["covered"]["from"], first["generated_at"])
        self.assertEqual(second["covered"]["to"], second["generated_at"])
        index = json.loads((self.reports / "index.json").read_text(encoding="utf-8"))
        self.assertEqual([r["run_id"] for r in index["runs"]], ["2026-12-16_02", "2026-12-16_01"])
        self.assertFalse(index["runs"][0]["covered_derived"])

    def test_no_key_keeps_pending(self):
        urls = [f"https://www.ettoday.net/news/{i}" for i in range(7)]
        titles = [f"全家便利商店新品第{i}波 鮮食門市開賣" for i in range(7)]
        pages = {u: (u, page(t, "2026-12-15T10:00:00+08:00", [LONG])) for u, t in zip(urls, titles)}
        feeds = payload([feed_entry(u, t, NOW - timedelta(hours=10)) for u, t in zip(urls, titles)])
        rep = run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=FakeLLM({}, available=False),
                           now=NOW, feeds=feeds)
        self.assertEqual(self.load("auto_news.json"), [])
        self.assertEqual(len(self.load("auto_news_pending.json")), 7, "沒有金鑰：通過查核者全部留待處理（T49）")
        self.assertTrue(any("llm_unavailable" in w for w in rep["warnings"]))

        # 有金鑰後，每次最多 5 篇
        answers = {t: {"relevant": True, "events": [fm_event(action=f"推出第{i}波新品", obj=f"第{i}波鮮食新品", topic="N3",
                                                             bmc="Value Propositions")], "new_terms": []}
                   for i, t in enumerate(titles)}
        llm = FakeLLM(answers)
        run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=llm, now=NOW + timedelta(days=1), feeds=[])
        self.assertEqual(len(llm.calls), 5)
        self.assertEqual(len(self.load("auto_news_pending.json")), 2)

    def test_pending_expires_after_45_days(self):
        u, t = "https://www.ettoday.net/news/9", "全家便利商店年終慶開跑 門市優惠"
        pages = {u: (u, page(t, "2026-12-15T10:00:00+08:00", [LONG]))}
        run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=FakeLLM({}, available=False), now=NOW,
                     feeds=payload([feed_entry(u, t, NOW - timedelta(hours=5))]))
        rep = run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=FakeLLM({}, available=False),
                           now=NOW + timedelta(days=46), feeds=[])
        self.assertEqual(self.load("auto_news_pending.json"), [])
        self.assertEqual(rep["quality"]["pending_expired"], 1)

    def test_invalid_bmc_stays_pending(self):
        u, t = "https://www.ettoday.net/news/3", "全家便利商店推出聯名鮮食 門市開賣"
        pages = {u: (u, page(t, "2026-12-15T10:00:00+08:00", [LONG]))}
        llm = FakeLLM({t: {"relevant": True, "events": [fm_event(topic="N3", bmc="Key Partners")], "new_terms": []}})
        run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=llm, now=NOW,
                     feeds=payload([feed_entry(u, t, NOW - timedelta(hours=5))]))
        self.assertEqual(self.load("auto_news.json"), [])
        self.assertEqual(len(self.load("auto_news_pending.json")), 1, "BMC 不屬於主題清單：留待處理（T45）")

    def test_domain_mismatch_and_noise(self):
        u1 = "https://www.ettoday.net/news/4"   # 實際跳到不同媒體
        u2 = "https://www.ettoday.net/news/5"   # 內文只是全家大小
        t1, t2 = "全家便利商店展店計畫曝光 門市擴張", "全家便利商店 週末全家大小出遊"
        pages = {u1: ("https://money.udn.com/x/1", page(t1, "2026-12-15T10:00:00+08:00", [LONG])),
                 u2: (u2, page(t2, "2026-12-15T10:00:00+08:00",
                               ["週末天氣晴朗，適合全家大小一起到郊外走走，享受陽光與美食，各地景點湧入大批遊客，交通單位提醒注意安全。" * 2]))}
        rep = run_news.run("familymart_daily", fetcher=FakeFetcher(pages), llm=FakeLLM({}), now=NOW,
                           feeds=payload([feed_entry(u1, t1, NOW - timedelta(hours=5)),
                                          feed_entry(u2, t2, NOW - timedelta(hours=5))]))
        q = rep["quality"]
        self.assertEqual(q["exclusion_reasons"]["domain_mismatch"], 1)  # T52
        self.assertEqual(q["noise_excluded"], 1)                         # T42
        self.assertEqual(self.load("auto_news_pending.json"), [])

    def test_stop_loss_keeps_old_data(self):
        urls = [f"https://www.ettoday.net/news/x{i}" for i in range(3)]
        titles = [f"全家便利商店消息{i} 門市" for i in range(3)]
        (self.data / "auto_news.json").write_text("[]", encoding="utf-8")
        rep = run_news.run("familymart_daily", fetcher=FakeFetcher({}), llm=FakeLLM({}), now=NOW,
                           feeds=payload([feed_entry(u, t, NOW - timedelta(hours=5)) for u, t in zip(urls, titles)]))
        self.assertTrue(any("stopped" in w for w in rep["warnings"]))


class CompetitorJobTests(Base):
    def test_daily_and_weekly(self):
        u1, t1 = "https://www.ettoday.net/news/c1", "統一超商推出聖誕促銷 會員優惠加碼"
        u2, t2 = "https://www.ettoday.net/news/c2", "萊爾富展店 門市數突破 1500 家"
        body1 = "統一超商今天宣布在全台門市推出聖誕節促銷活動，會員消費可以享有加碼優惠，活動到月底為止，涵蓋鮮食與飲品。"
        body2 = "萊爾富今天表示，截至 11 月底全台門市數達到 1500 家，並宣布與電信業者展開異業合作，會員可以兌換通訊優惠。"
        pages = {u1: (u1, page(t1, "2026-12-15T10:00:00+08:00", [body1])),
                 u2: (u2, page(t2, "2026-12-15T10:00:00+08:00", [body2]))}
        ev = fm_event(action="推出聖誕促銷", obj="聖誕促銷活動", topic="N3", bmc="Value Propositions")
        ev["company"] = "統一超商"
        llm = FakeLLM({t1: {"relevant": True, "events": [ev], "new_terms": []},
                       t2: {"relevant": True, "origin": "own_reporting",
                            "store_counts": [{"company": "萊爾富", "store_count": 1500, "as_of_date": "2026-11-30",
                                              "count_basis": "全台門市"}],
                            "partnerships": [{"company": "萊爾富", "partner": "電信業者", "summary_zh": "萊爾富與電信業者合作會員兌換優惠。",
                                              "summary_en": "Hi-Life partners with a telecom on member rewards.",
                                              "valid_from": None, "valid_to": None}]}})
        feeds = payload([feed_entry(u1, t1, NOW - timedelta(hours=5)), feed_entry(u2, t2, NOW - timedelta(hours=5))])
        run_news.run("competitor_daily", fetcher=FakeFetcher(pages), llm=llm, now=NOW, feeds=feeds)
        comp = self.load("competitor_news.json")
        self.assertEqual([c["id"] for c in comp], ["COMP_0001"])
        self.assertEqual(comp[0]["company"], "統一超商")
        run_news.run("competitor_weekly", fetcher=FakeFetcher(pages), llm=llm, now=NOW, feeds=[])
        stores = self.load("competitor_stores.json")
        hl = next(r for r in stores if r["company"] == "萊爾富")
        self.assertEqual((hl["store_count"], hl["as_of_date"]), (1500, "2026-11-30"))
        self.assertEqual(hl["alliances"][0]["partner"], "電信業者")
        for item in self.load("collect_queue.json"):
            self.assertTrue(set(process_news.jobs_for(item, news_lib.config("settings.json"))) <= set(item["done_jobs"]))
        st = self.load("state.json")
        self.assertIn("competitor_daily", st["jobs"])
        self.assertIn("competitor_weekly", st["jobs"])


if __name__ == "__main__":
    unittest.main()


class BackfillTests(Base):
    """F.6 回補：白名單、期間、分組、轉址無法解析排除、與每日流程同一套查核，標 backfill。"""

    def setUp(self):
        super().setUp()
        import backfill
        self.bf = backfill
        for name, value in [("DATA", self.data), ("BACKFILL_PENDING", self.data / "auto_news_backfill_pending.json"),
                            ("PENDING", self.data / "auto_news_pending.json")]:
            self.saved.append((backfill, name, getattr(backfill, name)))
            setattr(backfill, name, value)


    def test_spans_split_by_week(self):
        from datetime import date
        got = self.bf.spans(date(2026, 11, 18), date(2026, 12, 9))
        self.assertEqual([(a.isoformat(), b.isoformat()) for a, b in got],
                         [("2026-11-18", "2026-11-24"), ("2026-11-25", "2026-12-01"),
                          ("2026-12-02", "2026-12-08"), ("2026-12-09", "2026-12-09")])
    def test_backfill_week(self):
        from datetime import date
        s = news_lib.config("settings.json")
        t1, t2, t3 = "全家便利商店推出會員集點活動 全台門市同步", "全家便利商店會員集點活動 全台門市同步上路", "全家便利商店推出年菜預購"
        t4 = "統一超商推出聖誕促銷 會員優惠加碼"
        g = lambda n: f"https://news.google.com/rss/articles/{n}"
        u1, u3, u4 = "https://www.ettoday.net/news/b1", "https://www.ettoday.net/news/b3", "https://www.ettoday.net/news/b4"
        when = NOW - timedelta(days=3)
        src = {"title": "ETtoday新聞雲", "href": "https://www.ettoday.net"}

        def entry(link, title, w=when, source=src):
            return dict(feed_entry(link, f"{title} - {source['title']}", w), source=source)

        searches = [
            (news_lib.FM, "全家便利商店", {"entries": [
                entry(g("a"), t1), entry(g("b"), t2),                      # 同組，取一篇
                entry(g("c"), t3),                                         # 轉址無法解析
                entry(g("d"), "全家便利商店新聞", source={"title": "某部落格", "href": "https://blog.example.com"}),
                entry(g("e"), "全家便利商店舊聞", w=NOW - timedelta(days=30)),
            ]}),
            ("統一超商", "統一超商", {"entries": [entry(g("f"), t4)]}),
        ]
        resolved = {g("a"): u1, g("b"): u1, g("c"): None, g("f"): u4}
        body4 = "統一超商今天宣布在全台門市推出聖誕節促銷活動，會員消費可以享有加碼優惠，活動到月底為止，涵蓋鮮食與飲品。"
        pages = {u1: (u1, page(t1, iso_day(when), [LONG])), u4: (u4, page(t4, iso_day(when), [body4]))}
        ev4 = fm_event(action="推出聖誕促銷", obj="聖誕促銷活動", topic="N3", bmc="Value Propositions")
        ev4["company"] = "統一超商"
        llm = FakeLLM({t1: {"relevant": True, "events": [fm_event()]}, t4: {"relevant": True, "events": [ev4]}})
        rep = self.bf.run(date(2026, 12, 10), date(2026, 12, 17), fetcher=FakeFetcher(pages), llm=llm,
                          searches=searches, resolver=lambda links: {k: resolved.get(k) for k in links}, now=NOW,
                          gap=0)
        self.assertEqual(rep["search"]["not_whitelisted"], 1)
        self.assertEqual(rep["search"]["out_of_window"], 1)
        self.assertEqual(rep["search"]["grouped_duplicates"], 1)
        self.assertEqual(rep["search"]["unresolved_url"], 1)
        news = self.load("auto_news.json")
        self.assertEqual(len(news), 1)
        self.assertEqual(news[0]["collection"], "backfill")
        self.assertEqual(news[0]["sources"][0]["collection"], "backfill")
        comp = self.load("competitor_news.json")
        self.assertEqual([c["company"] for c in comp], ["統一超商"])
        self.assertEqual(rep["jobs"]["familymart_daily"]["new_by_company_bmc"],
                         {f"{news_lib.FM} | Customer Relationships": 1})
        self.assertIn("backfill", self.load("auto_news_trends.json"))
        st = self.load("state.json")
        self.assertEqual(st.get("jobs"), {}, "回補不更新每日任務的成功時間")


def iso_day(dt):
    return dt.isoformat(timespec="seconds")


class MergeRuleTests(unittest.TestCase):
    """E.7.3 v1.1：不同媒體報導同一件事合併；同一篇報導拆出的不同事件、相隔超過 3 天的不合併。"""

    def ev(self, eid, title, obj, summary, day, url):
        return {"id": eid, "company": "統一超商", "title": title, "published_at": f"2026-12-{day}T10:00:00+08:00",
                "event_identity": {"object": obj, "event_time": None, "action": "開設"}, "topic": "N2",
                "related_topics": [], "summary": {"zh": summary, "en": ""}, "revision_history": [],
                "sources": [{"source_id": "S" + eid, "url": url, "media": "工商時報", "grade": "B",
                             "origin": "own_reporting", "original_origin_id": "O" + eid}],
                "facts": [], "verification": {}, "report_count": 1}

    def test_same_story_merges_and_others_stay(self):
        a = self.ev("COMP_0001", "統一超商拓高雄航站搶旅運財", "高雄國際航站商場及高航門市",
                    "統一超商於高雄國際航站開出全新商場與高航門市，打造雙店布局。", 16, "https://a.example/1")
        b = self.ev("COMP_0002", "統一超商擴大機場版圖！高雄國際航站雙店布局", "高雄國際航站商場",
                    "統一超商於高雄國際航站開設商場，並設置出入境雙店布局。", 15, "https://b.example/2")
        c = self.ev("COMP_0003", "統一超商擴大機場版圖！高雄國際航站雙店布局", "Simple Fit冷藏專區",
                    "統一超商拓展健康冷藏專區至兩千間門市。", 15, "https://b.example/2")  # 同一篇的另一事件
        d = self.ev("COMP_0004", "統一超商高雄航站商場", "高雄國際航站商場",
                    "統一超商於高雄國際航站開設商場。", 1, "https://c.example/3")  # 超過 3 天
        out, log = process_news.consolidate([a, b, c, d])
        self.assertEqual([e["id"] for e in out], ["COMP_0002", "COMP_0003", "COMP_0004"])
        self.assertEqual(out[0]["merged_ids"], ["COMP_0001"])
        self.assertEqual(out[0]["report_count"], 2)
        self.assertEqual(len(log), 1)


class FactDedupeTests(unittest.TestCase):
    def event(self):
        src = lambda sid, oid: {"source_id": sid, "original_origin_id": oid, "origin": "own_reporting", "grade": "B"}
        fact = lambda n, zh, sid, value=None, unit=None: {
            "fact_id": f"COMP_0009_F{n:02d}", "content": {"zh": zh, "en": zh}, "source_ids": [sid],
            "value": value, "unit": unit, "period": None, "scope": None, "is_financial": False,
            "conflicting_claims": []}
        return {"id": "COMP_0009", "company": "統一超商", "verification": {},
                "sources": [src("S1", "O1"), src("S2", "O2")],
                "facts": [fact(1, "機場型商場布局9家7-ELEVEN門市。", "S1", 9, "家"),
                          fact(2, "高雄國際機場每年約有700萬人次旅運商機。", "S1", 700, "萬人次"),
                          fact(3, "統一超商全台機場店已達9家。", "S2", 9, "家")]}

    def test_fold_keeps_first_and_merges_sources(self):
        ev = self.event()
        gone = process_news.fold_facts(ev, [["COMP_0009_F01", "COMP_0009_F03"]])
        self.assertEqual(gone, ["COMP_0009_F03"])
        self.assertEqual([f["fact_id"] for f in ev["facts"]], ["COMP_0009_F01", "COMP_0009_F02"])
        self.assertEqual(ev["facts"][0]["source_ids"], ["S1", "S2"])
        self.assertEqual(ev["facts"][0]["fact_status"], "已查證")  # 兩個獨立採訪來源

    def test_fold_ignores_unknown_and_single_ids(self):
        ev = self.event()
        self.assertEqual(process_news.fold_facts(ev, [["COMP_0009_F01"], ["X", "COMP_0009_F02"]]), [])
        self.assertEqual(len(ev["facts"]), 3)

    def test_dedupe_asks_llm_and_tolerates_bad_answer(self):
        ev = self.event()
        llm = FakeLLM({"機場店已達9家": {"groups": [["COMP_0009_F01", "COMP_0009_F03"]]}})
        self.assertEqual(process_news.dedupe_facts(ev, llm), ["COMP_0009_F03"])
        ev2 = self.event()
        self.assertEqual(process_news.dedupe_facts(ev2, FakeLLM({})), [])  # 回傳格式不對時不動資料
        self.assertEqual(len(ev2["facts"]), 3)

    def test_new_fact_id_after_removal_does_not_collide(self):
        ev = self.event()
        process_news.fold_facts(ev, [["COMP_0009_F01", "COMP_0009_F03"]])
        self.assertEqual(process_news.next_fact_id(ev), "COMP_0009_F03")
        ev["facts"].append({"fact_id": "COMP_0009_F03"})
        self.assertEqual(process_news.next_fact_id(ev), "COMP_0009_F04")
