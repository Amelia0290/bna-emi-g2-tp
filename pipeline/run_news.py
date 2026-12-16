"""新聞任務入口（PRD E.6、F.1）。

用法：
  python pipeline/run_news.py --job familymart_daily     # 每天 06:00，接在財報抓取之後
  python pipeline/run_news.py --job competitor_daily     # 每天 08:00
  python pipeline/run_news.py --job competitor_weekly    # 每週一 10:00

每次先跑一次收集（補上排程前一小時內的新報導），再處理自己的任務。
沒有 LLM_API_KEY 或額度用完時，通過查核的報導留在待處理檔，流程照常結束（T49、T60）。
"""
import argparse
import sys
from datetime import timedelta

import collect
from llm_client import Gemini
from news_lib import (DATA, FM, Fetcher, VERSIONS, config, has_causal_word, iso, load_json, new_report_path,
                      now_tw, parse_dt, write_json)
from process_news import JOBS, PENDING, QUEUE, quarter_of, run_job

STATE = DATA / "state.json"
TRENDS = DATA / "auto_news_trends.json"
DA = DATA / "auto_da.json"
TERMS = DATA / "topic_term_candidates.json"


def blank_state():
    return {"schema_version": "1.0", "last_success_at": None, "last_run_id": None, "next_news_seq": 1,
            "next_competitor_seq": 1, "next_partnership_seq": 1, "last_stock_date": None,
            "no_verified_news_streak": 0, "stock_quarantine_streak": 0, "news_collect_started": None, "jobs": {}}


def quarters_between(first, last):
    y, q = int(first[:4]), int(first[5])
    out = []
    while f"{y}Q{q}" <= last:
        out.append(f"{y}Q{q}")
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
    return out


def build_trends(events, topics, now, started):
    """只計算自動收集開始後的季度（尚無 8 季回補，避免把沒收集的季度畫成 0）。"""
    codes = [t["code"] for t in topics["topics"]]
    current = quarter_of(now)
    first = quarter_of(parse_dt(started) or now)
    rows = []
    for qt in quarters_between(first, current):
        evs = [e for e in events if e["quarter"] == qt and e.get("status") == "tagged"]
        by = {c: sum(1 for e in evs if e["topic"] == c) for c in codes}
        rows.append({"quarter": qt, "status": "in_progress" if qt == current else "complete",
                     "total": len(evs), "by_topic": by})
    return {"as_of": now.date().isoformat(), "collection_started": started, "quarters": rows[-8:],
            "note": "已採用的獨立事件數，不等同完整媒體報導量或營運成果；只含自動收集開始後的季度",
            "versions": {"trend_version": VERSIONS["trend_version"], "topics_version": topics["version"]}}


def build_da(events, trends, topics, settings, now):
    """DA3：只用已完成的季度找連續遞增或突增，解讀用固定句型產生，不寫因果。"""
    st = settings["trends"]
    done = [q for q in trends["quarters"] if q["status"] == "complete"]
    names = {t["code"]: (t["name_zh"], t["name_en"], t["bmc"]) for t in topics["topics"]}
    interps, n = [], 0
    for code, (zh, en, bmc) in names.items():
        if not bmc:
            continue
        series = [(q["quarter"], q["by_topic"].get(code, 0)) for q in done]
        hits = []
        last = series[-st["streak_quarters"]:]
        if len(last) == st["streak_quarters"] and all(last[i][1] < last[i + 1][1] for i in range(len(last) - 1)):
            hits.append(("streak", [q for q, _ in last], f"{code} 連續 {len(last)} 季遞增"))
        if len(series) >= 2:
            prev = series[:-1]
            avg = sum(v for _, v in prev) / len(prev)
            qt, v = series[-1]
            if v >= st["spike_min_count"] and avg and v >= st["spike_ratio"] * avg:
                hits.append(("spike", [qt], f"{code} 在 {qt} 突增"))
        for kind, qs, trend in hits:
            n += 1
            basis = [e["id"] for e in events if e["topic"] == code and e["quarter"] in qs][:10]
            zh_text = f"{zh}相關事件在 {'、'.join(qs)} 的則數{'逐季增加' if kind == 'streak' else '明顯高於前幾季'}，對應 BMC 的 {bmc[0]}，值得持續觀察。"
            en_text = (f"{en} events {'rose each quarter' if kind == 'streak' else 'were well above earlier quarters'} "
                       f"in {', '.join(qs)}, relevant to the BMC element {bmc[0]}.")
            interps.append({"id": f"DA3-A{n}", "trend": trend, "trend_kind": kind, "quarters": qs,
                            "bmc_element": bmc[0], "basis": basis, "interpretation": {"zh": zh_text, "en": en_text},
                            "type": "分析推論",
                            "status": "needs_review" if has_causal_word(zh_text) or not basis else "auto_published"})
    counts = {}
    for e in events:
        counts[e["topic"]] = counts.get(e["topic"], 0) + 1
    return {"as_of": now.date().isoformat(), "tag_counts": [{"topic": k, "count": v} for k, v in sorted(counts.items())],
            "interpretations": interps}


def run(job_name, fetcher=None, llm=None, now=None, feeds=None):
    settings, topics, grades = config("settings.json"), config("topics.json"), config("media_grades.json")
    now = now or now_tw()
    state = load_json(STATE, blank_state())
    for k, v in blank_state().items():
        state.setdefault(k, v)
    state.setdefault("news_collect_started", iso(now))

    # 先收集一次；收集失敗只記警告
    collect_failed = False
    try:
        queue = collect.run_once(settings, now, feeds) if feeds is not None else collect.run_once(settings, now)
    except Exception as e:  # pragma: no cover - 網路錯誤
        print(f"collect failed: {e}", file=sys.stderr)
        queue, collect_failed = load_json(QUEUE, []), True

    job = JOBS[job_name]
    out_path = DATA / job["output"]
    ctx = {"settings": settings, "topics": topics, "grades": grades, "now": now, "state": state,
           "fetcher": fetcher or Fetcher(settings), "llm": llm or Gemini(settings["llm"]["model"]),
           "queue": queue, "pending": load_json(PENDING, []), "output": load_json(out_path, []),
           "collect_failed": collect_failed}
    res = run_job(job_name, ctx)
    report = res["report"]
    report["candidates"] = res["candidates"]
    report["llm_available"] = ctx["llm"].available

    report_path = new_report_path(now.date().isoformat())
    report["run_id"] = report_path.stem
    state = res["state"]
    if res["stop"]:
        # 停損：不更新正式資料，只寫日報與狀態
        report["warnings"].append(f"stopped: {res['stop']}；正式資料維持上次版本")
        write_json(report_path, report)
        write_json(STATE, state)
        print(f"{job_name}: stopped ({res['stop']}), report {report_path.name}")
        return report

    write_json(out_path, res["output"])
    write_json(PENDING, res["pending"])
    write_json(QUEUE, res["queue"])
    if res["new_terms"]:
        terms = load_json(TERMS, [])
        terms.extend(res["new_terms"])
        write_json(TERMS, terms)
    if job_name == "familymart_daily":
        trends = build_trends(res["output"], topics, now, state["news_collect_started"])
        write_json(TRENDS, trends)
        write_json(DA, build_da(res["output"], trends, topics, settings, now))
        state["last_success_at"] = iso(now)
        state["last_run_id"] = report_path.stem
        state["no_verified_news_streak"] = state.get("familymart_daily_fault_streak", 0)
    write_json(report_path, report)
    write_json(STATE, state)
    print(f"{job_name}: new {len(report['new_ids'])}, pending {report['quality']['news_pending']}, "
          f"checked {report['quality']['news_checked']}, warnings {len(report['warnings'])}")
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True, choices=sorted(JOBS))
    args = ap.parse_args()
    run(args.job)
    return 0


if __name__ == "__main__":
    sys.exit(main())
