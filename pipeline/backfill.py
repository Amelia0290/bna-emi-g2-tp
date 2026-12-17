"""一次性新聞回補（PRD 附錄 F.6、E.7.2、E.7.4）。不放進排程，用 GitHub Actions 手動執行。

做法：
1. 用 Google News RSS 的 after:、before: 依公司與查詢詞搜尋指定期間，取得標題、媒體、日期。
2. 只留白名單（A、B、C 級）媒體、日期在期間內的報導；同一公司依標題相似度分組，每組取一篇代表。
3. 用瀏覽器打開 Google News 轉址連結，取得原文網址；無法解析就排除（unresolved_url），不以其他來源代替。
4. 取得的原文走每日流程同一套 V1～V5 查核、AI 擷取與標註（process_news.run_job）。
5. 回補不受每次 5 篇與 45 天限制，未完成的存 data/auto_news_backfill_pending.json；
   回補產生的事件與來源標 collection: "backfill"，日報另存一份，趨勢檔註明回補期間。

用法：
  python pipeline/backfill.py --from 2026-12-10 --to 2026-12-17
"""
import argparse
import copy
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlparse

import feedparser

import collect
from llm_client import Gemini, LLMInvalid, LLMUnavailable
from news_lib import (DATA, FM, GRADE_ORDER, Fetcher, VERSIONS, config, grade_for_host, host_of, iso, load_json,
                      new_report_path, now_tw, write_report, parse_dt, similarity, write_json)
from process_news import JOBS, PENDING, jobs_for, run_job
import run_news

BACKFILL_PENDING = DATA / "auto_news_backfill_pending.json"
JOB_ORDER = ["familymart_daily", "competitor_daily", "competitor_weekly"]
GOOGLE_HOSTS = ("news.google.com", "consent.google.com", "www.google.com", "google.com")


# ---------------- 1. 搜尋 ----------------
def queries(settings):
    out = [(FM, q) for q in settings["news"]["queries"]]
    for company, qs in settings["competitor"]["queries"].items():
        out.extend((company, q) for q in qs)
    return out


def search_url(settings, query, start, end):
    """before: 不含當天，所以用 end + 1 天。"""
    q = f"{query} after:{start.isoformat()} before:{(end + timedelta(days=1)).isoformat()}"
    return settings["news"]["backfill_rss_template"].format(q=quote(q))


def strip_source(title, source_name):
    suffix = f" - {source_name}" if source_name else ""
    return title[: -len(suffix)].strip() if suffix and title.endswith(suffix) else title.strip()


def candidates(parsed_by_query, settings, grades, start, end):
    """parsed_by_query：[(公司, 查詢詞, feedparser 結果)]。回傳 (候選清單, 統計)。"""
    stats = {"entries": 0, "not_whitelisted": 0, "out_of_window": 0, "grouped_duplicates": 0,
             "no_company_match": 0, "search_errors": []}
    seen, items = set(), []
    for company, query, parsed in parsed_by_query:
        if parsed is None or (parsed.get("bozo") and not parsed.get("entries")):
            stats["search_errors"].append(query)
            continue
        for e in parsed.get("entries", []):
            stats["entries"] += 1
            link = (e.get("link") or "").strip()
            src = e.get("source") or {}
            source_name, source_href = src.get("title"), src.get("href")
            title = strip_source((e.get("title") or ""), source_name)
            if not link or not title or link in seen:
                continue
            seen.add(link)
            grade, media = grade_for_host(host_of(source_href), grades)
            if grade not in ("A", "B", "C"):
                stats["not_whitelisted"] += 1
                continue
            published = collect.entry_time(e)
            if not published or not (start <= published.date() <= end):
                stats["out_of_window"] += 1
                continue
            found = collect.classify(title, "", settings)
            if found is None:
                if company == FM:  # 標題沒有全家字樣，F.4 不歸全家
                    stats["no_company_match"] += 1
                    continue
                hints = settings["competitor"]["query_hints"]
                weekly = any(h in title for h in hints["stores"] + hints["partnerships"])
                found = ("competitor", [company], "stores_partnerships" if weekly else "news_marketing")
            scope, companies, kind = found
            items.append({"google_url": link, "url": None, "title": title, "media": media, "grade": grade,
                          "published_at": iso(published), "scope": scope, "companies": companies, "kind": kind,
                          "query": query, "collection": "backfill"})

    # 同公司、標題相似且 3 天內為一組，取等級最高、最早的一篇
    items.sort(key=lambda x: (GRADE_ORDER[x["grade"]], x["published_at"]))
    reps = []
    th = settings["news"]["dedupe"]["title_similarity_min"]
    win = settings["news"]["dedupe"]["window_days"]
    for it in items:
        d = parse_dt(it["published_at"]).date()
        dup = any(r["companies"][0] == it["companies"][0] and similarity(r["title"], it["title"]) >= th
                  and abs((parse_dt(r["published_at"]).date() - d).days) <= win for r in reps)
        if dup:
            stats["grouped_duplicates"] += 1
        else:
            reps.append(it)
    return reps, stats


def spans(start, end, days=7):
    """把期間切成每段最多 7 天，避免一次查詢的筆數上限漏掉新聞。"""
    out, s = [], start
    while s <= end:
        e = min(s + timedelta(days=days - 1), end)
        out.append((s, e))
        s = e + timedelta(days=1)
    return out


def fetch_searches(settings, start, end):
    out = []
    for company, q in queries(settings):
        for s, e in spans(start, end):
            url = search_url(settings, q, s, e)
            try:
                parsed = feedparser.parse(url, agent=settings["http"]["user_agent"])
            except Exception as err:  # pragma: no cover - 網路錯誤
                print(f"search error {q} {s}~{e}: {err}", file=sys.stderr)
                parsed = None
            out.append((company, q, parsed))
            time.sleep(1)
    return out


# ---------------- 3. 用瀏覽器解析 Google News 轉址 ----------------
def resolve_with_browser(links, timeout_s=20):  # pragma: no cover - 需要瀏覽器
    from playwright.sync_api import sync_playwright

    def off_google(u):
        h = (urlparse(u).hostname or "").lower()
        return u.startswith("http") and not any(h == g or h.endswith("." + g) for g in GOOGLE_HOSTS)

    out = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="zh-TW")
        ctx.route("**/*", lambda r: r.abort() if r.request.resource_type in ("image", "media", "font")
                  else r.continue_())
        page = ctx.new_page()
        for link in links:
            try:
                page.goto(link, timeout=timeout_s * 1000, wait_until="commit")
                page.wait_for_url(off_google, timeout=timeout_s * 1000, wait_until="commit")
                out[link] = page.url
            except Exception as e:
                print(f"unresolved {link[:80]}: {type(e).__name__}", file=sys.stderr)
                out[link] = None
            time.sleep(1)
        browser.close()
    return out


# ---------------- AI 呼叫節流 ----------------
class PacedLLM:
    """每次呼叫間隔 gap 秒；格式不符重試一次；額度用完後其餘任務不再呼叫。"""

    def __init__(self, llm, gap):
        self.llm, self.gap, self.last, self.stopped = llm, gap, 0.0, None
        self.calls = 0
        self.retry_wait = 60 if gap else 0

    @property
    def available(self):
        return self.llm.available

    def _call(self, *args):
        delay = self.gap - (time.monotonic() - self.last)
        if delay > 0:
            time.sleep(delay)
        self.last = time.monotonic()
        self.calls += 1
        return self.llm.generate_json(*args)

    def generate_json(self, instruction, data, schema):
        if self.stopped:
            raise LLMUnavailable(self.stopped)
        for attempt in range(2):  # 服務暫時忙碌（429、5xx、連線）等 60 秒再試一次，仍失敗才停
            try:
                try:
                    return self._call(instruction, data, schema)
                except LLMInvalid:
                    return self._call(instruction, data, schema)
            except LLMUnavailable as e:
                if attempt == 0 and not str(e).startswith(("LLM_API_KEY", "http 400", "http 401", "http 403")):
                    time.sleep(self.retry_wait)
                    continue
                self.stopped = str(e)
                raise


# ---------------- 主流程 ----------------
def run(start, end, fetcher=None, llm=None, searches=None, resolver=None, now=None, max_llm=120, gap=6.0):
    settings, topics, grades = config("settings.json"), config("topics.json"), config("media_grades.json")
    now = now or now_tw()
    searches = searches if searches is not None else fetch_searches(settings, start, end)
    reps, stats = candidates(searches, settings, grades, start, end)

    resolver = resolver or resolve_with_browser
    resolved = resolver([r["google_url"] for r in reps]) if reps else {}
    queue, unresolved = [], 0
    for r in reps:
        final = resolved.get(r["google_url"])
        if not final:
            unresolved += 1
            continue
        item = dict(r, url=final, collected_at=iso(now))
        queue.append(item)
    stats["unresolved_url"] = unresolved
    stats["representatives"] = len(reps)

    state = load_json(run_news.STATE, run_news.blank_state())
    for k, v in run_news.blank_state().items():
        state.setdefault(k, v)
    keep_keys = {k: copy.deepcopy(v) for k, v in state.items() if k == "jobs" or k.endswith("_fault_streak")}

    s_bf = copy.deepcopy(settings)  # 回補不受每次 5 篇、45 天限制（E.7.4）
    s_bf["news"]["max_llm_items_per_run"] = max_llm
    s_bf["news"]["pending_max_age_days"] = 3650
    paced = PacedLLM(llm or Gemini(settings["llm"]["model"]), gap)
    fetcher = fetcher or Fetcher(settings)
    bf_pending = load_json(BACKFILL_PENDING, [])
    backfill_urls = {q["url"] for q in queue} | {p["url"] for p in bf_pending}

    report = {"job": "backfill", "method": "PRD F.6", "period": {"from": start.isoformat(), "to": end.isoformat()},
              "generated_at": iso(now), "search": stats, "jobs": {}, "warnings": [], "versions": VERSIONS,
              "ai_model": settings["llm"]["model"]}
    for job_name in JOB_ORDER:
        job = JOBS[job_name]
        out_path = DATA / job["output"]
        output = load_json(out_path, [])
        before_ids = {e.get("id") for e in output} if job["mode"] == "events" else {
            a["event_id"] for r in output for a in r.get("alliances", [])}
        ctx = {"settings": s_bf, "topics": topics, "grades": grades, "now": now, "state": state,
               "fetcher": fetcher, "llm": paced, "queue": queue, "pending": bf_pending, "output": output,
               "collect_failed": False}
        res = run_job(job_name, ctx)
        queue, bf_pending, state = res["queue"], res["pending"], res["state"]
        out = res["output"]
        mark_backfill(out, job, before_ids, backfill_urls)
        write_json(out_path, out)
        if res["new_terms"]:
            terms = load_json(run_news.TERMS, [])
            terms.extend(dict(t, collection="backfill") for t in res["new_terms"])
            write_json(run_news.TERMS, terms)
        jr = res["report"]
        report["jobs"][job_name] = {"candidates": res["candidates"], "new_ids": jr["new_ids"],
                                    "llm_calls_reports": jr["llm_calls_reports"], "quality": jr["quality"],
                                    "exclusion_rate_flag": res["stop"]}
        report["warnings"].extend(jr["warnings"])
        if job_name == "familymart_daily":
            summarize_bmc(report["jobs"][job_name], out, jr["new_ids"])
        elif job_name == "competitor_daily":
            summarize_bmc(report["jobs"][job_name], out, jr["new_ids"])
    report["llm_calls"] = paced.calls
    report["llm_stopped"] = paced.stopped

    # 回補只更新事件編號序號，不改每日任務的成功時間與連續失敗計數
    state.update(copy.deepcopy(keep_keys))
    write_json(run_news.STATE, state)
    write_json(BACKFILL_PENDING, bf_pending)
    report["backfill_pending"] = len(bf_pending)

    # 每日待處理檔裡若有同一篇已在回補完成，移除以免重複呼叫 AI
    done_urls = set()
    for name in ("auto_news.json", "competitor_news.json"):
        for ev in load_json(DATA / name, []):
            done_urls.update(src["url"] for src in ev.get("sources", []))
    daily_pending = load_json(PENDING, [])
    kept = [p for p in daily_pending if p["url"] not in done_urls and p.get("rss_url") not in done_urls]
    report["daily_pending_resolved_by_backfill"] = len(daily_pending) - len(kept)
    write_json(PENDING, kept)

    events = load_json(DATA / "auto_news.json", [])
    started = state.get("news_collect_started") or iso(now)
    trends = run_news.build_trends(events, topics, now, started)
    trends["backfill"] = {"from": start.isoformat(), "to": end.isoformat(), "method": "PRD F.6",
                          "note": "此期間含一次性回補，來源為 Google News 搜尋，與每日收集方式不同，則數不宜直接比較"}
    write_json(run_news.TRENDS, trends)
    write_json(run_news.DA, run_news.build_da(events, trends, topics, settings, now,
                                              previous=load_json(run_news.DA, None)))

    path = new_report_path(now.date().isoformat())
    report["run_id"] = path.stem
    report.setdefault("job", "backfill")
    report.setdefault("as_of", now.date().isoformat())
    report.setdefault("generated_at", iso(now))
    report["covered"] = {"from": start.isoformat(), "to": end.isoformat()}
    write_report(path, report)
    print(f"backfill {start}~{end}: reps {len(reps)}, resolved {len(queue)}, llm calls {paced.calls}, "
          f"pending {len(bf_pending)}, stopped {paced.stopped}, report {path.name}")
    for name, j in report["jobs"].items():
        print(f"  {name}: new {len(j['new_ids'])}, quality {j['quality']['exclusion_reasons']}")
    return report


def mark_backfill(output, job, before_ids, backfill_urls):
    if job["mode"] == "events":
        for ev in output:
            if ev["id"] not in before_ids:
                ev["collection"] = "backfill"
            for src in ev["sources"]:
                if src["url"] in backfill_urls:
                    src["collection"] = "backfill"
    else:
        for rec in output:
            for src in rec.get("sources", []):
                if src["url"] in backfill_urls:
                    src["collection"] = "backfill"
            for a in rec.get("alliances", []):
                if a["event_id"] not in before_ids:
                    a["collection"] = "backfill"


def summarize_bmc(job_report, output, new_ids):
    by = {}
    for ev in output:
        if ev["id"] in new_ids:
            key = f"{ev['company']} | {ev['bmc_element'] or '無 BMC'}"
            by[key] = by.get(key, 0) + 1
    job_report["new_by_company_bmc"] = by


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--max-llm", type=int, default=120)
    args = ap.parse_args()
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    if end < start or (end - start).days > 40:
        raise SystemExit("期間要在 40 天內，且結束日不可早於開始日")
    run(start, end, max_llm=args.max_llm)
    return 0


if __name__ == "__main__":
    sys.exit(main())
