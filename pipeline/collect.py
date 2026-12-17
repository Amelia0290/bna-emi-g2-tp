"""每小時收集各媒體 RSS（PRD 附錄 F.1、F.2、F.4）。不使用 AI、不需金鑰。

只做關鍵字篩選與網址去重，符合者存 data/collect_queue.json（網址、標題、媒體、發布時間、對象）。
不符者不保存。處理完成或逾 45 天即移除。
"""
import calendar
import sys
from datetime import datetime, timedelta, timezone

import feedparser

from news_lib import DATA, FM, TAIPEI, config, fingerprint, iso, load_json, now_tw, parse_dt, title_noise, write_json

QUEUE = DATA / "collect_queue.json"


def match_terms(settings):
    rel = settings["news"]["relevance"]
    terms = {FM: rel["strong_terms"] + rel["weak_terms"]}
    for company, queries in settings["competitor"]["queries"].items():
        terms[company] = [q.split()[0] for q in queries]
    return terms


def classify(title, clue, settings):
    """回傳 (scope, companies, kind) 或 None。F.4：提到全家就歸 familymart。"""
    text = f"{title}\n{clue}"
    low = text.lower()
    hits = [c for c, ts in match_terms(settings).items() if any(t.lower() in low for t in ts)]
    if FM in hits and not title_noise(text, settings, FM):
        return "familymart", [FM], "news"
    rivals = [c for c in hits if c != FM]
    if not rivals:
        return None
    hints = settings["competitor"]["query_hints"]
    weekly = any(h in text for h in hints["stores"] + hints["partnerships"])
    return "competitor", rivals, "stores_partnerships" if weekly else "news_marketing"


def entry_time(entry):
    for key in ("published_parsed", "updated_parsed"):
        st = entry.get(key)
        if st:
            return datetime.fromtimestamp(calendar.timegm(st), tz=timezone.utc).astimezone(TAIPEI)
    return None


def collect(feeds_payload, queue, settings, now):
    """feeds_payload: [(feed_config, 已解析的 feedparser 結果)]。回傳 (新 queue, 統計)。"""
    seen = {q["url"] for q in queue}
    stats = {"feeds": 0, "entries": 0, "added": 0, "feed_errors": []}
    for feed, parsed in feeds_payload:
        if parsed is None or (parsed.get("bozo") and not parsed.get("entries")):
            stats["feed_errors"].append(feed["media"])
            continue
        stats["feeds"] += 1
        for e in parsed.get("entries", []):
            stats["entries"] += 1
            url, title = (e.get("link") or "").strip(), (e.get("title") or "").strip()
            if not url or not title or url in seen:
                continue
            found = classify(title, e.get("summary") or "", settings)
            if not found:
                continue
            scope, companies, kind = found
            published = entry_time(e)
            queue.append({
                "url": url, "title": title, "media": feed["media"], "grade": feed["grade"],
                "published_at": iso(published) if published else None,
                "scope": scope, "companies": companies, "kind": kind, "collected_at": iso(now),
            })
            seen.add(url)
            stats["added"] += 1
    limit = now - timedelta(days=settings["collect"]["queue_max_age_days"])
    queue = [q for q in queue if (parse_dt(q["collected_at"]) or now) > limit]
    return queue, stats


def roc_datetime(day, hms=None):
    """民國年 1151216 + 時間 64139 → 台灣時間 datetime；格式不符回傳 None。"""
    d, t = str(day or "").strip(), str(hms or "").strip()
    if not (d.isdigit() and len(d) in (6, 7)):
        return None
    t = t.zfill(6) if t.isdigit() else "000000"
    try:
        return datetime(int(d[:-4]) + 1911, int(d[-4:-2]), int(d[-2:]), int(t[:2]), int(t[2:4]), int(t[4:]),
                        tzinfo=TAIPEI)
    except ValueError:
        return None


def collect_official(api_payload, queue, now):
    """重大訊息（A 級）：接口只回傳最新一天，所以官方說明一併存入佇列（公開申報資料，非新聞全文）。
    api_payload: [(api_config, 解析後的 JSON 陣列或 None)]。回傳 (queue, 統計)。"""
    seen = {q["url"] for q in queue}
    stats = {"apis": 0, "matched": 0, "added": 0, "api_errors": []}
    for api, rows in api_payload:
        if not (api.get("title_field") and api.get("date_field")):
            continue
        if not isinstance(rows, list):
            stats["api_errors"].append(api["media"])
            continue
        stats["apis"] += 1
        for row in rows:
            row = {str(k).strip(): v for k, v in row.items()}  # 證交所鍵名帶尾端空白
            if str(row.get(api["code_field"], "")).strip() not in api["codes"]:
                continue
            stats["matched"] += 1
            title = " ".join(str(row.get(api["title_field"]) or "").split())
            published = roc_datetime(row.get(api["date_field"]), row.get(api.get("time_field")))
            key = "|".join(str(row.get(k, "")).strip() for k in (api["code_field"], api["date_field"],
                                                                api.get("time_field") or "")) + "|" + title
            url = f"{api['url']}#{fingerprint(key)}"
            if not title or url in seen:
                continue
            fact_day = roc_datetime(row.get(api.get("fact_date_field")))
            queue.append({"url": url, "title": title, "media": api["media"], "grade": api["grade"],
                          "published_at": iso(published) if published else None, "scope": api["scope"],
                          "companies": api["companies"], "kind": "official",
                          "official_text": str(row.get(api.get("text_field")) or "").strip(),
                          "fact_date": fact_day.date().isoformat() if fact_day else None, "collected_at": iso(now)})
            seen.add(url)
            stats["added"] += 1
    return queue, stats


def fetch_official(settings, sources):
    import requests
    payload = []
    for api in sources.get("official_api", []):
        try:
            r = requests.get(api["url"], headers={"User-Agent": settings["http"]["user_agent"]},
                             timeout=settings["http"]["timeout_seconds"])
            rows = r.json() if r.status_code == 200 else None
        except Exception as e:  # 單一接口失敗不影響其他來源
            print(f"official api error {api['media']}: {e}", file=sys.stderr)
            rows = None
        payload.append((api, rows))
    return payload


def fetch_feeds(settings, sources):
    payload = []
    for feed in sources["rss"]:
        try:
            parsed = feedparser.parse(feed["url"], agent=settings["http"]["user_agent"])
        except Exception as e:  # 單一來源失敗不影響其他來源
            print(f"feed error {feed['media']}: {e}", file=sys.stderr)
            parsed = None
        payload.append((feed, parsed))
    return payload


def run_once(settings, now, payload=None, official_payload=None):
    """收集一次並寫回佇列，回傳新佇列。payload、official_payload 給測試用（測試未給時不連網抓重大訊息）。"""
    sources = config("sources.json")
    if payload is None:
        payload = fetch_feeds(settings, sources)
        if official_payload is None:
            official_payload = fetch_official(settings, sources)
    queue, stats = collect(payload, load_json(QUEUE, []), settings, now)
    queue, ostats = collect_official(official_payload or [], queue, now)
    write_json(QUEUE, queue)
    print(f"collect: {stats}; official_api: {ostats}; queue size {len(queue)}")
    if payload and len(stats["feed_errors"]) == len(payload):
        raise RuntimeError("all feeds failed")
    return queue


def main():
    run_once(config("settings.json"), now_tw())
    return 0


if __name__ == "__main__":
    sys.exit(main())
