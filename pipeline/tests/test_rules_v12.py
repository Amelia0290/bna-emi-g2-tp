"""2026-12-17 規則修正的離線測試（不連網、不需金鑰）。

對應 PRD 驗收：
- T44 事件合併（event_merge_version 1.2）：標題或摘要相似只當線索，事件對象也要相符才合併
- T61 事實查證（fact_check_version 1.1）：數字必須出現在原文；轉載不算獨立來源；財務數字口徑不全不能標已查證
- T47 DA3（trend_version 1.1）：遞增與遞減、突增比前一季、N7 也偵測、新趨勢才產生、AI 含因果詞重試後 needs_review
- 重大訊息（附錄 F.2）：櫃買中心、證交所接口納入 A 級來源
執行：python -m unittest discover -s pipeline/tests -v
"""
import json
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import collect  # noqa: E402
import news_lib  # noqa: E402
import process_news  # noqa: E402
import run_news  # noqa: E402
from llm_client import LLMUnavailable  # noqa: E402
from test_news import NOW, Base, FakeFetcher, FakeLLM, fm_event  # noqa: E402

TOPICS = news_lib.config("topics.json")
SETTINGS = news_lib.config("settings.json")


def ident(title, obj, summary, day=15, event_time=None, url=None):
    return {"title": title, "object": obj, "summary": summary, "event_time": event_time,
            "published": datetime(2026, 12, day, 9, tzinfo=news_lib.TAIPEI), "urls": {url or f"https://x/{title}"}}


class MergeRuleTests(unittest.TestCase):
    def test_summary_alone_no_longer_merges_different_stories(self):
        # 真實案例 NEWS_0036：兩則不同新聞因摘要相似 80% 被 v1.1 合併
        a = ident("影音／搶聖誕商機！PK全家三麗鷗白金吊飾 7-11抽黃金、萊爾富IP商品", "三麗鷗白金吊飾",
                  "全家便利商店推出聖誕節優惠活動，消費滿額可兌換商品。")
        b = ident("超商咖啡優惠懶人包！7/11大杯拿鐵2杯99元 全家、萊爾富", "大杯拿鐵優惠",
                  "全家便利商店推出聖誕節優惠活動，消費滿額可兌換商品。")
        self.assertEqual(process_news.same_event(a, b), (False, None))

    def test_similar_title_different_object_not_merged(self):
        a = ident("全家便利商店推出聯名新品 限定商品開賣", "三麗鷗白金吊飾", "全家推出三麗鷗聯名吊飾。")
        b = ident("全家便利商店推出聯名新品 限定商品登場", "寶可夢集換卡牌", "全家開賣寶可夢卡牌組合。")
        self.assertFalse(process_news.same_event(a, b)[0])

    def test_known_limit_near_identical_objects(self):
        # 已知限制：對象只差一個屬性（口味）時，文字比對分不出來，仍會合併；需要 AI 或人工判斷
        a = ident("全家便利商店推出聯名霜淇淋 限定口味開賣", "草莓聯名霜淇淋", "全家推出草莓聯名霜淇淋。")
        b = ident("全家便利商店推出聯名霜淇淋 限定口味登場", "抹茶聯名霜淇淋", "全家推出另一款抹茶口味。")
        self.assertTrue(process_news.same_event(a, b)[0])

    def test_same_story_still_merges(self):
        a = ident("全家便利商店推出會員集點活動 全台門市同步", "會員集點活動", "全家宣布在全台門市推出新的會員集點活動。")
        b = ident("全家便利商店會員集點活動上路 全台門市適用", "會員集點活動", "全家宣布在全台門市推出新的會員集點活動。")
        ok, basis = process_news.same_event(a, b)
        self.assertTrue(ok)
        self.assertIn("事件對象", basis)

    def test_event_dates_far_apart_not_merged(self):
        a = ident("全家會員集點活動", "會員集點活動", "全家推出會員集點活動。", event_time="2026-12-15")
        b = ident("全家會員集點活動", "會員集點活動", "全家推出會員集點活動。", event_time="2026-12-01")
        self.assertFalse(process_news.same_event(a, b)[0])

    def test_version_bumped(self):
        self.assertEqual(news_lib.VERSIONS["event_merge_version"], "1.2")
        self.assertEqual(news_lib.VERSIONS["fact_check_version"], "1.1")


class NumberCheckTests(unittest.TestCase):
    def test_number_formats(self):
        body = "全台門市達4,504家，營收865.35億元，成長6.5%。"
        for v in (4504, 4504.0, 865.35, 6.5):
            self.assertTrue(news_lib.number_in_text(v, body), v)
        for v in (4600, 999, True, "4504"):
            self.assertFalse(news_lib.number_in_text(v, body), v)

    def test_fabricated_fact_dropped(self):
        result = {"events": [{"facts": [
            {"zh": "門市 4,504 家", "value": 4504}, {"zh": "營收 999 億", "value": 999}, {"zh": "無數字", "value": None}]}]}
        self.assertEqual(process_news.drop_unsupported_numbers(result, "全台門市達4,504家"), 1)
        self.assertEqual([f["zh"] for f in result["events"][0]["facts"]], ["門市 4,504 家", "無數字"])


def src(sid, media, grade="B", origin="own_reporting", wire=None, sketch=None, url=None, kind="rss", companies=None):
    return {"source_id": sid, "media": media, "url": url or f"https://www.cna.com.tw/{sid}", "title": "全家門市數",
            "date": "2026-12-15", "grade": grade, "verification": {"status": "verified", "access": "open", "checks": {}},
            "processed_at": "t", "ai_model": "m", "kind": kind, "companies": companies or [news_lib.FM],
            "wire_origin": wire, "sketch": sketch}


def pend(published="2026-12-15T09:00:00+08:00"):
    return {"title": "全家門市突破4,504家", "published_at": published}


def fin_event(value=4504, unit="店", period="2026-11", scope="全台", origin="own_reporting"):
    return fm_event(action="公布門市數", obj="全台門市數", topic="N2", bmc="Channels", facts=[
        {"zh": "全台門市數 4,504 家", "en": "4,504 stores", "value": value, "unit": unit, "period": period,
         "scope": scope, "is_financial": True}]) | {"origin": origin}


class EvidenceOriginTests(unittest.TestCase):
    JOB = process_news.JOBS["familymart_daily"]

    def apply(self, events, state, source, e=None, published="2026-12-15T09:00:00+08:00"):
        return process_news.apply_event(events, e or fin_event(), source, pend(published), self.JOB, state, NOW, "m")

    def test_wire_copy_not_independent(self):
        events, state = [], {}
        self.apply(events, state, src("S1", "中央社"))
        self.apply(events, state, src("S2", "聯合新聞網", grade="C", wire="中央社", url="https://udn.com/2"))
        self.apply(events, state, src("S3", "經濟日報", wire="中央社", url="https://money.udn.com/3"))
        ev = events[0]
        by = {s["source_id"]: s for s in ev["sources"]}
        self.assertEqual(by["S3"]["origin"], "copy")
        self.assertEqual(by["S3"]["original_origin_id"], by["S1"]["original_origin_id"])
        self.assertEqual(ev["facts"][0]["fact_status"], "尚未獨立證實")  # 中央社＋轉載＝1 個獨立來源

    def test_same_body_copy_detected_by_sketch(self):
        body = "全家便利商店宣布全台門市達4,504家，並將持續展店，同時推出新店型與鮮食商品，提升服務。" * 3
        events, state = [], {}
        self.apply(events, state, src("S1", "中央社", sketch=news_lib.body_sketch(body)))
        self.apply(events, state, src("S2", "經濟日報", sketch=news_lib.body_sketch("記者報導：" + body),
                                      url="https://money.udn.com/2"))
        self.assertEqual(events[0]["sources"][1]["origin"], "copy")
        self.assertEqual(events[0]["facts"][0]["fact_status"], "尚未獨立證實")

    def test_two_independent_b_sources_verify_and_usable(self):
        events, state = [], {}
        self.apply(events, state, src("S1", "中央社", sketch=news_lib.body_sketch("中央社自己採訪的內容" * 20)))
        self.apply(events, state, src("S2", "經濟日報", sketch=news_lib.body_sketch("經濟日報另外採訪的不同內容" * 20),
                                      url="https://money.udn.com/2"))
        f = events[0]["facts"][0]
        self.assertEqual((f["fact_status"], f["usable_in_calculation"], f["checks"]["V8"]), ("已查證", True, "pass"))

    def test_financial_missing_scope_not_verified(self):
        events, state = [], {}
        e = fin_event(scope=None)
        self.apply(events, state, src("S1", "櫃買中心", grade="A", kind="official",
                                      url="https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O#x"), e)
        f = events[0]["facts"][0]
        self.assertEqual((f["fact_status"], f["checks"]["V8"], f["usable_in_calculation"]), ("尚未獨立證實", "fail", False))

    def test_official_exchange_source_is_direct_a(self):
        events, state = [], {}
        self.apply(events, state, src("S1", "櫃買中心", grade="A", kind="official",
                                      url="https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O#x"),
                   fin_event(origin="company_announcement"))
        self.assertEqual(events[0]["facts"][0]["fact_status"], "已查證")
        # 交易所來源只對該公司算官方
        other = src("S2", "證交所", grade="A", kind="official", companies=["統一超商"],
                    url="https://openapi.twse.com.tw/v1/opendata/t187ap04_L#y")
        self.assertFalse(process_news.official_source(other, news_lib.FM))


def ev(i, quarter, topic="N3", event_status="reported"):
    return {"id": f"NEWS_{i:04d}", "company": news_lib.FM, "quarter": quarter, "topic": topic, "title": f"事件{i}",
            "status": "tagged", "event_status": event_status}


def trends_of(counts, topic="N3", current="2026Q4"):
    events, i = [], 0
    for q, n in counts.items():
        for _ in range(n):
            i += 1
            events.append(ev(i, q, topic))
    quarters = [{"quarter": q, "status": "complete", "total": n, "by_topic": {topic: n}} for q, n in counts.items()]
    quarters.append({"quarter": current, "status": "in_progress", "total": 0, "by_topic": {}})
    return events, {"quarters": quarters}


class GoodLLM:
    available, model = True, "fake"

    def __init__(self, out):
        self.out, self.calls = out, 0

    def generate_json(self, instruction, data, schema):
        self.calls += 1
        return self.out


class DA3Tests(unittest.TestCase):
    def test_streak_down_and_longest_run_only(self):
        events, t = trends_of({"2025Q3": 9, "2025Q4": 7, "2026Q1": 5, "2026Q2": 3, "2026Q3": 1})
        found = run_news.detect_trends(t, TOPICS, SETTINGS)
        self.assertEqual([(f["kind"], f["direction"], len(f["quarters"])) for f in found], [("streak", "down", 5)])

    def test_spike_compares_previous_quarter_not_average(self):
        # 前一季 2、更早很高：與前一季比是突增（舊版用平均就偵測不到）
        events, t = trends_of({"2026Q1": 20, "2026Q2": 2, "2026Q3": 6})
        kinds = [f["kind"] for f in run_news.detect_trends(t, TOPICS, SETTINGS)]
        self.assertIn("spike", kinds)

    def test_n7_detected_with_null_bmc(self):
        events, t = trends_of({"2026Q1": 1, "2026Q2": 2, "2026Q3": 3}, topic="N7")
        da = run_news.build_da(events, t, TOPICS, SETTINGS, NOW)
        rec = da["interpretations"][0]
        self.assertEqual((rec["topic"], rec["bmc_element"], rec["method"]), ("N7", None, "template"))
        self.assertNotIn("對應 BMC 的", rec["interpretation"]["zh"])

    def test_causal_llm_retried_then_needs_review(self):
        events, t = trends_of({"2026Q1": 1, "2026Q2": 2, "2026Q3": 3})
        llm = GoodLLM({"zh": "因為聯名活動增加，導致新聞變多", "en": "More news because of promotions.",
                       "bmc_element": "Value Propositions"})
        da = run_news.build_da(events, t, TOPICS, SETTINGS, NOW, llm=llm)
        self.assertEqual(llm.calls, 2)
        self.assertEqual(da["interpretations"][0]["status"], "needs_review")

    def test_good_llm_published_and_kept_next_run(self):
        events, t = trends_of({"2026Q1": 1, "2026Q2": 2, "2026Q3": 3})
        llm = GoodLLM({"zh": "產品與行銷相關事件連續三季增加，與價值主張有關。",
                       "en": "Product events rose for three quarters, related to value propositions.",
                       "bmc_element": "Value Propositions"})
        da = run_news.build_da(events, t, TOPICS, SETTINGS, NOW, llm=llm)
        rec = da["interpretations"][0]
        self.assertEqual((rec["status"], rec["method"], rec["id"]), ("auto_published", "llm", "DA3-N3-streak_up-2026Q3"))
        self.assertEqual(set(rec["basis"]), {e["id"] for e in events})
        da2 = run_news.build_da(events, t, TOPICS, SETTINGS, NOW, llm=llm, previous=da)
        self.assertEqual((llm.calls, da2["interpretations"]), (1, da["interpretations"]))  # 不重新產生

    def test_unavailable_llm_falls_back_to_template(self):
        class NoKey:
            available = False
        events, t = trends_of({"2026Q1": 1, "2026Q2": 2, "2026Q3": 3})
        rec = run_news.build_da(events, t, TOPICS, SETTINGS, NOW, llm=NoKey())["interpretations"][0]
        self.assertEqual((rec["method"], rec["status"]), ("template", "auto_published"))

    def test_conflicting_events_not_counted(self):
        events = [ev(1, "2026Q4"), ev(2, "2026Q4", event_status="conflicting")]
        da = run_news.build_da(events, {"quarters": []}, TOPICS, SETTINGS, NOW)
        self.assertEqual(next(c["count"] for c in da["tag_counts"] if c["topic"] == "N3"), 1)

    def test_english_causal_words_caught(self):
        self.assertTrue(news_lib.has_causal_word("News rose due to promotions"))
        self.assertTrue(news_lib.has_causal_word("活動帶動新聞"))
        self.assertFalse(news_lib.has_causal_word("與價值主張有關"))


TPEX = {"media": "櫃買中心", "grade": "A", "url": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O",
        "code_field": "SecuritiesCompanyCode", "codes": ["5903"], "title_field": "主旨", "date_field": "發言日期",
        "time_field": "發言時間", "text_field": "說明", "fact_date_field": "事實發生日", "scope": "familymart",
        "companies": [news_lib.FM]}
TWSE = dict(TPEX, media="證交所", url="https://openapi.twse.com.tw/v1/opendata/t187ap04_L", code_field="公司代號",
            codes=["2912"], scope="competitor", companies=["統一超商"])


class OfficialApiTests(Base):
    ROWS = [{"SecuritiesCompanyCode": "5903", "主旨": "公告本公司11月合併營收\r\n", "發言日期": "1151210",
             "發言時間": "173000", "說明": "1.事實發生日:115/12/10\n2.全台門市4,504家", "事實發生日": "1151210"},
            {"SecuritiesCompanyCode": "6492", "主旨": "其他公司", "發言日期": "1151210", "發言時間": "90000"}]

    def test_collect_parses_roc_strips_keys_and_filters_codes(self):
        twse_rows = [{"公司代號": "2912", "主旨 ": "統一超商董事會決議", "發言日期": "1151216", "發言時間": "64139"}]
        q, st = collect.collect_official([(TPEX, self.ROWS), (TWSE, twse_rows), (dict(TPEX, media="壞掉"), None)], [], NOW)
        self.assertEqual([(x["title"], x["scope"], x["published_at"]) for x in q],
                         [("公告本公司11月合併營收", "familymart", "2026-12-10T17:30:00+08:00"),
                          ("統一超商董事會決議", "competitor", "2026-12-16T06:41:39+08:00")])
        self.assertEqual((st["matched"], st["api_errors"]), (2, ["壞掉"]))
        q2, st2 = collect.collect_official([(TPEX, self.ROWS)], q, NOW)
        self.assertEqual((len(q2), st2["added"]), (2, 0))  # 重跑不重複

    def test_official_item_processed_without_web_page(self):
        queue, _ = collect.collect_official([(TPEX, self.ROWS)], [], NOW)
        answer = fin_event(period="2026-12", origin="company_announcement")
        answer["facts"][0]["period"] = "2026-12"
        llm = FakeLLM({"公告本公司11月合併營收": {"relevant": True, "events": [answer], "new_terms": []}})
        ctx = {"settings": SETTINGS, "topics": TOPICS, "grades": news_lib.config("media_grades.json"), "now": NOW,
               "state": {}, "fetcher": FakeFetcher({}), "llm": llm, "queue": queue, "pending": [], "output": []}
        res = process_news.run_job("familymart_daily", ctx)
        self.assertIsNone(res["stop"])
        e = res["output"][0]
        self.assertEqual((e["grade"], e["sources"][0]["kind"]), ("A", "official"))
        self.assertEqual(e["facts"][0]["fact_status"], "已查證")
        self.assertIn("2.全台門市4,504家", llm.calls[0])  # 官方說明就是送給 AI 的原文


if __name__ == "__main__":
    unittest.main()
