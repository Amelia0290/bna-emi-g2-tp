"""每小時收集各媒體 RSS（PRD 附錄 F.1、F.2、F.4）。不使用 AI、不需金鑰。

只做關鍵字篩選與網址去重，符合者存 data/collect_queue.json（網址、標題、媒體、發布時間、對象）。
不符者不保存。處理完成或逾 45 天即移除。
"""
import calendar
import sys
from datetime import datetime, timedelta, timezone

import feedparser

from news_lib import DATA, FM, TAIPEI, config, iso, load_json, now_tw, parse_dt, title_noise, write_json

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


def run_once(settings, now, payload=None):
    """收集一次並寫回佇列，回傳新佇列。payload 給測試用。"""
    sources = config("sources.json")
    if payload is None:
        payload = fetch_feeds(settings, sources)
    # 重大訊息接口：主旨與日期欄位尚未實測（sources.json TODO(verify)），欄位未填前不收集
    skipped = [a["media"] for a in sources.get("official_api", []) if not (a.get("title_field") and a.get("date_field"))]
    queue, stats = collect(payload, load_json(QUEUE, []), settings, now)
    write_json(QUEUE, queue)
    print(f"collect: {stats}; official_api skipped (unverified fields): {skipped}; queue size {len(queue)}")
    if payload and len(stats["feed_errors"]) == len(payload):
        raise RuntimeError("all feeds failed")
    return queue


def main():
    run_once(config("settings.json"), now_tw())
    return 0


if __name__ == "__main__":
    sys.exit(main())
