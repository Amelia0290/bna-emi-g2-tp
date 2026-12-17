"""一次性重整：用新版事件同一性規則（event_merge_version 1.1）把已存事件裡的重複合併。

同一件事被不同媒體報導、先前各算一則的，合成一則，來源與事實併入最早發布的那則，
被併入的事件編號記在 merged_ids 與 revision_history。之後每日流程用同一套規則，不再需要重跑。

用法：python pipeline/consolidate_events.py
"""
import sys

import run_news
from news_lib import DATA, VERSIONS, config, iso, load_json, new_report_path, now_tw, write_json, write_report
from process_news import consolidate


def main():
    now = now_tw()
    settings, topics = config("settings.json"), config("topics.json")
    report = {"job": "consolidate_events", "generated_at": iso(now), "versions": VERSIONS, "files": {}}
    for name in ("auto_news.json", "competitor_news.json"):
        events = load_json(DATA / name, [])
        merged, log = consolidate(events)
        write_json(DATA / name, merged)
        report["files"][name] = {"before": len(events), "after": len(merged), "merges": log}
        print(f"{name}: {len(events)} -> {len(merged)}")
    events = load_json(DATA / "auto_news.json", [])
    state = load_json(run_news.STATE, {})
    trends = run_news.build_trends(events, topics, now, state.get("news_collect_started") or iso(now))
    old = load_json(run_news.TRENDS, {})
    if old.get("backfill"):
        trends["backfill"] = old["backfill"]
    write_json(run_news.TRENDS, trends)
    write_json(run_news.DA, run_news.build_da(events, trends, topics, settings, now,
                                              previous=load_json(run_news.DA, None)))
    path = new_report_path(now.date().isoformat())
    report["run_id"] = path.stem
    report.setdefault("job", "consolidate_events")
    report.setdefault("as_of", now.date().isoformat())
    write_report(path, report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
