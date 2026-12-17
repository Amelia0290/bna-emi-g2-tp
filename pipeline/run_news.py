"""新聞任務入口（PRD E.6、F.1）。

用法：
  python pipeline/run_news.py --job familymart_daily     # 每天 06:00，接在財報抓取之後
  python pipeline/run_news.py --job competitor_daily     # 每天 08:00
  python pipeline/run_news.py --job competitor_weekly    # 每週一 10:00

每次先跑一次收集（補上排程前一小時內的新報導），再處理自己的任務。
沒有 LLM_API_KEY 或額度用完時，通過查核的報導留在待處理檔，流程照常結束（T49、T60）。
"""
import argparse
import json
import sys
from datetime import timedelta

import collect
from llm_client import Gemini, LLMInvalid, LLMUnavailable
from news_lib import (DATA, FM, Fetcher, VERSIONS, config, has_causal_word, iso, load_json, new_report_path, write_report,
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
        evs = [e for e in events if e["quarter"] == qt and counted(e)]
        by = {c: sum(1 for e in evs if e["topic"] == c) for c in codes}
        rows.append({"quarter": qt, "status": "in_progress" if qt == current else "complete",
                     "total": len(evs), "by_topic": by})
    return {"as_of": now.date().isoformat(), "collection_started": started, "quarters": rows[-8:],
            "note": "已採用的獨立事件數，不等同完整媒體報導量或營運成果；只含自動收集開始後的季度",
            "versions": {"trend_version": VERSIONS["trend_version"], "topics_version": topics["version"]}}


COUNTED_STATUS = ("reported", "verified")
DA3_INSTRUCTION = "\n".join([
    "任務：data 是程式偵測到的新聞主題數量趨勢與相關新聞標題。請寫一句話說明這個趨勢與商業模式圖（BMC）哪個要素有關。",
    "只能寫「與哪個要素有關」「同期出現」，不可寫因果；不可用：因為、導致、造成、使得、促使、所以、歸因於、推升、帶動；"
    "英文不可用 because、due to、caused、led to、drove、resulted in。",
    "不可寫新聞以外的事實或數字；則數只代表已收錄事件量，不代表營運成果。",
    "bmc_element 只能從 data 的 bmc_options 選一個；清單為空時填 null。zh 為繁體中文 60 字內，en 為對應英文一句。",
])


def da3_schema(options):
    return {"type": "object", "required": ["zh", "en", "bmc_element"],
            "properties": {"zh": {"type": "string", "minLength": 5, "maxLength": 80},
                           "en": {"type": "string", "minLength": 5, "maxLength": 300},
                           "bmc_element": {"enum": (options or []) + [None]}}}


def counted(e):
    return e.get("status") == "tagged" and e.get("event_status", "reported") in COUNTED_STATUS


def detect_trends(trends, topics, settings):
    """E.7.5 趨勢偵測（程式判斷，只看完整季度）：
    - 連續型：到最新完整季度為止，連續 streak_quarters 季以上嚴格遞增或嚴格遞減（取最長的一段，不重複列出子區間）
    - 突發型：最新完整季度 ≥ 前一季的 spike_ratio 倍，且至少 spike_min_count 則
    七類主題都偵測（N7 也算，BMC 為 null）。"""
    st = settings["trends"]
    done = [q for q in trends["quarters"] if q["status"] == "complete"]
    found = []
    for t in topics["topics"]:
        code = t["code"]
        vals = [q["by_topic"].get(code, 0) for q in done]
        names = [q["quarter"] for q in done]
        if len(vals) >= 2:
            j = len(vals) - 1
            up = vals[j - 1] < vals[j]
            i = j
            while i > 0 and (vals[i - 1] < vals[i] if up else vals[i - 1] > vals[i]):
                i -= 1
            if vals[j - 1] != vals[j] and j - i + 1 >= st["streak_quarters"]:
                d = "up" if up else "down"
                found.append({"id": f"DA3-{code}-streak_{d}-{names[j]}", "topic": t, "kind": "streak", "direction": d,
                              "quarters": names[i:j + 1], "counts": vals[i:j + 1]})
            prev, cur = vals[j - 1], vals[j]
            if cur >= st["spike_min_count"] and cur >= st["spike_ratio"] * prev:
                found.append({"id": f"DA3-{code}-spike-{names[j]}", "topic": t, "kind": "spike", "direction": "up",
                              "quarters": names[j - 1:j + 1], "counts": [prev, cur]})
    return found


def describe(tr):
    t = tr["topic"]
    how = {"up": "連續遞增", "down": "連續遞減"}[tr["direction"]] if tr["kind"] == "streak" else "較前一季突增"
    return (f"{t['code']} {t['name_zh']}在 {'、'.join(tr['quarters'])} 的已收錄事件數為 "
            f"{'、'.join(map(str, tr['counts']))}，{how}")


def template_text(tr):
    """沒有 AI 可用時的固定句型（不寫因果）；BMC 只有一個選項時才直接對應，否則列出可能要素。"""
    t, bmc = tr["topic"], tr["topic"]["bmc"]
    how_zh = {"up": "逐季增加", "down": "逐季減少"}[tr["direction"]] if tr["kind"] == "streak" else "明顯高於前一季"
    how_en = {"up": "rose each quarter", "down": "fell each quarter"}[tr["direction"]] if tr["kind"] == "streak" \
        else "were well above the previous quarter"
    rel_zh = f"與 BMC 的 {'或'.join(bmc)} 有關" if bmc else "屬外部環境（PESTEL），不對應 BMC 要素"
    rel_en = f"related to the BMC element {' or '.join(bmc)}" if bmc else "an external (PESTEL) factor, not a BMC element"
    return ({"zh": f"{t['name_zh']}相關事件在 {'、'.join(tr['quarters'])} 的則數{how_zh}，{rel_zh}，值得持續觀察。",
             "en": f"{t['name_en']} events {how_en} in {', '.join(tr['quarters'])}, {rel_en}."},
            bmc[0] if len(bmc) == 1 else None)


def build_da(events, trends, topics, settings, now, llm=None, previous=None):
    """DA3／DA4。已存在的解讀保留不重算；只有新偵測到的趨勢才產生解讀（E.7.5）：
    有 AI 時請 AI 寫，含因果詞重試一次，仍不合格標 needs_review 不上線；AI 不可用時用不含因果的固定句型。"""
    fm = [e for e in events if counted(e) and e.get("company", FM) == FM]
    existing = {i["id"]: i for i in (previous or {}).get("interpretations", []) if str(i.get("id", "")).startswith("DA3-N")}
    interps = list(existing.values())
    ids = {e["id"] for e in events}
    for tr in detect_trends(trends, topics, settings):
        if tr["id"] in existing:
            continue
        code, options = tr["topic"]["code"], tr["topic"]["bmc"]
        basis = [e["id"] for e in fm if e["topic"] == code and e["quarter"] in tr["quarters"]]
        rec = {"id": tr["id"], "trend": describe(tr), "trend_kind": tr["kind"], "direction": tr["direction"],
               "topic": code, "quarters": tr["quarters"], "basis": basis, "type": "分析推論",
               "generated_at": iso(now), "versions": {"trend_version": VERSIONS["trend_version"]}}
        done = False
        if llm is not None and getattr(llm, "available", True):
            data = json.dumps({"trend": rec["trend"], "bmc_options": options,
                               "news": [{"id": e["id"], "title": e["title"]} for e in fm if e["id"] in basis][:20]},
                              ensure_ascii=False)
            for _ in range(2):  # 首次 + 含因果詞時重試一次
                try:
                    out = llm.generate_json(DA3_INSTRUCTION, data, da3_schema(options))
                except LLMUnavailable:
                    break
                except LLMInvalid:
                    continue
                rec.update(interpretation={"zh": out["zh"], "en": out["en"]}, bmc_element=out["bmc_element"],
                           method="llm", ai_model=getattr(llm, "model", None))
                bad_bmc = (out["bmc_element"] is None) != (not options)
                if not has_causal_word(out["zh"]) and not has_causal_word(out["en"]) and not bad_bmc:
                    rec["status"] = "auto_published"
                    done = True
                    break
                rec.update(status="needs_review", review_reason="causal_wording" if not bad_bmc else "invalid_bmc")
            if not done and rec.get("method") == "llm":
                done = True  # AI 有回覆但不合格：保留 needs_review，不上線
        if not done:
            text, bmc = template_text(tr)
            rec.update(interpretation=text, bmc_element=bmc, method="template", ai_model=None,
                       status="needs_review" if has_causal_word(text["zh"]) else "auto_published")
        if not basis or not all(b in ids for b in basis):
            rec.update(status="needs_review", review_reason="basis_missing")
        interps.append(rec)
    counts = {}
    for e in fm:
        counts[e["topic"]] = counts.get(e["topic"], 0) + 1
    return {"as_of": now.date().isoformat(),
            "tag_counts": [{"topic": t["code"], "count": counts.get(t["code"], 0)} for t in topics["topics"]],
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
        write_report(report_path, report)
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
        write_json(DA, build_da(res["output"], trends, topics, settings, now, llm=ctx["llm"],
                                previous=load_json(DA, None)))
        state["last_success_at"] = iso(now)
        state["last_run_id"] = report_path.stem
        state["no_verified_news_streak"] = state.get("familymart_daily_fault_streak", 0)
    write_report(report_path, report)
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
