"""新聞處理共用流程（PRD E.6 步驟 4～12、E.7.2～E.7.7、E.9、S19）。

同一套流程跑三個任務：
- familymart_daily：全家新聞，每天 06:00，輸出 data/auto_news.json
- competitor_daily：競爭者新聞與行銷活動，每天 08:00，輸出 data/competitor_news.json
- competitor_weekly：門市數與異業合作，每週一 10:00，輸出 data/competitor_stores.json

每個任務每次 AI 最多處理 5 篇個別報導；來源與關聯查核通過但未完成者存
data/auto_news_pending.json（job_scope 區分任務），最多 45 天。
"""
import copy
import re
from datetime import datetime, timedelta

from llm_client import LLMInvalid, LLMUnavailable
from news_lib import (DATA, FM, GRADE_ORDER, VERSIONS, bigrams, check_source, fingerprint, host_of, iso, load_json,
                      SAME_COPY_MIN, number_in_text, parse_dt, similarity, sketch_similarity, title_noise, write_json)

PENDING = DATA / "auto_news_pending.json"
QUEUE = DATA / "collect_queue.json"
OFFICIAL_DOMAINS = {FM: "family.com.tw", "統一超商": "7-11.com.tw", "萊爾富": "hilife.com.tw", "OK mart": "okmart.com.tw"}
FACT_STATUSES = ["已查證", "尚未獨立證實", "來源資訊矛盾", "分析推論"]

JOBS = {
    "familymart_daily": {"output": "auto_news.json", "prefix": "NEWS_", "seq": "next_news_seq", "mode": "events",
                         "companies": [FM]},
    "competitor_daily": {"output": "competitor_news.json", "prefix": "COMP_", "seq": "next_competitor_seq",
                         "mode": "events", "companies": ["統一超商", "萊爾富", "OK mart"]},
    "competitor_weekly": {"output": "competitor_stores.json", "prefix": "PART_", "seq": "next_partnership_seq",
                          "mode": "stores", "companies": [FM, "統一超商", "萊爾富", "OK mart"]},
}


def official_check(item):
    """重大訊息：收集時已確認 HTTP 200、JSON 可解析、網域相符（V1、V2）；V3、V4 網頁比對不適用（附錄 F.2）。
    依公司代號篩選，企業關聯（V5）成立。"""
    return {"outcome": "pass", "checks": {"V1": "pass", "V2": "pass", "V3": None, "V4": None, "V5": "pass"},
            "access": "open", "reason": None, "page_title": item["title"], "final_url": item["url"], "grade": "A",
            "body": item.get("official_text") or item["title"], "wire_origin": None, "sketch": None}


def jobs_for(item, settings):
    """這筆收集到的報導要由哪些任務處理。"""
    if item["scope"] == "familymart":
        hints = settings["competitor"]["query_hints"]
        weekly = any(h in item["title"] for h in hints["stores"] + hints["partnerships"])
        return ["familymart_daily"] + (["competitor_weekly"] if weekly else [])
    if item["scope"] == "competitor":
        return ["competitor_weekly"] if item.get("kind") == "stores_partnerships" else ["competitor_daily"]
    return []


# ---------------- LLM 提示與 schema ----------------
def event_schema(companies, topics):
    codes = [t["code"] for t in topics["topics"]]
    fact = {"type": "object", "required": ["zh", "en", "value", "unit", "period", "scope", "is_financial"],
            "properties": {"zh": {"type": "string", "minLength": 2}, "en": {"type": "string", "minLength": 2},
                           "value": {"type": ["number", "null"]}, "unit": {"type": ["string", "null"]},
                           "period": {"type": ["string", "null"]}, "scope": {"type": ["string", "null"]},
                           "is_financial": {"type": "boolean"}}}
    event = {"type": "object",
             "required": ["company", "action", "object", "event_time", "location", "summary_zh", "summary_en",
                          "topic", "related_topics", "topic_basis", "bmc_element", "sentiment", "origin",
                          "activity_from", "activity_to", "facts"],
             "properties": {
                 "company": {"enum": companies}, "action": {"type": "string", "minLength": 2},
                 "object": {"type": "string"}, "event_time": {"type": ["string", "null"]},
                 "location": {"type": ["string", "null"]},
                 "summary_zh": {"type": "string", "minLength": 10, "maxLength": 200},
                 "summary_en": {"type": "string", "minLength": 10, "maxLength": 400},
                 "topic": {"enum": codes}, "related_topics": {"type": "array", "items": {"enum": codes}},
                 "topic_basis": {"type": "string", "minLength": 2, "maxLength": 60},
                 "bmc_element": {"type": ["string", "null"]}, "sentiment": {"enum": ["positive", "negative", None]},
                 "origin": {"enum": ["company_announcement", "own_reporting", "unknown"]},
                 "activity_from": {"type": ["string", "null"]}, "activity_to": {"type": ["string", "null"]},
                 "facts": {"type": "array", "maxItems": 5, "items": fact}}}
    term = {"type": "object", "required": ["term", "suggested_topic", "reason"],
            "properties": {"term": {"type": "string"}, "suggested_topic": {"enum": codes}, "reason": {"type": "string"}}}
    return {"type": "object", "required": ["relevant", "events"],
            "properties": {"relevant": {"type": "boolean"},
                           "events": {"type": "array", "maxItems": 3, "items": event},
                           "new_terms": {"type": "array", "maxItems": 3, "items": term}}}


def event_instruction(companies, topics):
    lines = [f"{t['code']} {t['name_zh']}：BMC 只能選 {t['bmc'] or '[null]'}；線索詞 {('、'.join(t['keywords']))}"
             for t in topics["topics"]]
    return "\n".join([
        f"任務：閱讀一篇台灣新聞，找出目標企業（{'、'.join(companies)}）在報導中的核心商業行動。",
        "relevant：內文確實在講目標企業的台灣業務（或與其有直接商業關聯的事件）才填 true；家庭用語如『全家大小』不算。",
        "events：每個真正獨立的商業行動一筆，最多 3 筆；同一行動的不同面向不要拆開。無法歸入下列七類時回傳空陣列。",
        "主題只能從下列七類選一個主要主題（topic），依核心商業行動判斷，不依詞頻：",
        *lines,
        "bmc_element 必須是該主題允許的值之一，N7 填 null。topic_basis 用 40 字內說明歸類理由。",
        "summary_zh 用繁體中文（台灣）自己的話改寫 1 到 2 句，summary_en 為對應英文；不可照抄原文，不可寫因果推論。",
        "origin：報導內容主要來自公司公告或新聞稿填 company_announcement；記者自行採訪填 own_reporting；看不出來填 unknown。",
        "activity_from、activity_to：行銷活動或合作的有效期間，報導有寫才填 YYYY-MM-DD，否則 null。",
        "facts：最多 5 項重要事實，每項中英各一句；有數字才填 value、unit、period、scope（合併/個體/全台等口徑），否則 null。",
        "facts 之間不可重複：意思相同的事實（例如同一個數字換句話說）只寫一項。",
        "is_financial：營收、獲利、毛利等財務數字填 true。只能寫報導裡明確寫出的事實。",
        "sentiment：對該企業商業影響方向 positive 或 negative，判斷不出填 null。",
        "new_terms：若出現七類詞彙表沒有、但能幫助分類的新詞，最多 3 個，附建議主題與理由；沒有就空陣列。",
    ])


def stores_schema(companies):
    store = {"type": "object", "required": ["company", "store_count", "as_of_date", "count_basis"],
             "properties": {"company": {"enum": companies}, "store_count": {"type": ["integer", "null"], "minimum": 1},
                            "as_of_date": {"type": ["string", "null"], "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                            "count_basis": {"type": ["string", "null"]}}}
    part = {"type": "object", "required": ["company", "partner", "summary_zh", "summary_en", "valid_from", "valid_to"],
            "properties": {"company": {"enum": companies}, "partner": {"type": "string", "minLength": 1},
                           "summary_zh": {"type": "string", "minLength": 5, "maxLength": 200},
                           "summary_en": {"type": "string", "minLength": 5, "maxLength": 400},
                           "valid_from": {"type": ["string", "null"]}, "valid_to": {"type": ["string", "null"]}}}
    return {"type": "object", "required": ["relevant", "store_counts", "partnerships", "origin"],
            "properties": {"relevant": {"type": "boolean"},
                           "store_counts": {"type": "array", "maxItems": 4, "items": store},
                           "partnerships": {"type": "array", "maxItems": 3, "items": part},
                           "origin": {"enum": ["company_announcement", "own_reporting", "unknown"]}}}


def stores_instruction(companies):
    return "\n".join([
        f"任務：閱讀一篇台灣新聞，只擷取這些便利商店的門市數與異業合作：{'、'.join(companies)}。",
        "store_counts：報導明確寫出的全台門市數才填。as_of_date 只能用報導明寫的統計基準日（例如『截至 11 月底』填該月最後一天），",
        "報導沒有寫統計基準日就填 null，不可用報導日期代替。count_basis 寫口徑，例如『全台門市』。",
        "partnerships：報導明確寫出的異業合作、策略聯盟或聯名合作；summary 用自己的話改寫 1 句；有效期間有寫才填 YYYY-MM-DD。",
        "origin：內容主要來自公司公告填 company_announcement；記者自行採訪填 own_reporting；看不出來填 unknown。",
        "relevant：報導確實提到上述企業的門市數或合作才填 true。只能寫報導裡明確寫出的內容。",
    ])


def validate_events(result, topics):
    """E.9 輸出驗證：BMC 必須屬於主題清單；有任何不合法值整篇留待處理（T45）。"""
    allowed = {t["code"]: t["bmc"] for t in topics["topics"]}
    for ev in result["events"]:
        bmc = allowed[ev["topic"]]
        if (not bmc and ev["bmc_element"] is not None) or (bmc and ev["bmc_element"] not in bmc):
            raise LLMInvalid(f"bmc {ev['bmc_element']} not allowed for {ev['topic']}")
        if ev["topic"] in ev["related_topics"]:
            ev["related_topics"] = [t for t in ev["related_topics"] if t != ev["topic"]]


# ---------------- 事件合併與事實查證 ----------------
EXCHANGE_DOMAINS = ("www.tpex.org.tw", "openapi.twse.com.tw", "mops.twse.com.tw")


def official_source(source, company):
    """直接支持的 A 級官方來源：公司官網，或交易所/公開資訊觀測站的該公司重大訊息。"""
    if source["grade"] != "A":
        return False
    host = host_of(source["url"])
    if source.get("kind") == "official" and host in EXCHANGE_DOMAINS:
        return company in (source.get("companies") or [company])
    dom = OFFICIAL_DOMAINS.get(company)
    return bool(dom) and (host == dom or host.endswith("." + dom))


def fact_status(fact, sources_by_id, company):
    """V7～V10（保守版）：
    - 有直接支持的 A 級官方來源 → 已查證
    - 有 2 個以上可確認獨立（記者自行採訪、不同媒體）的 A/B 來源 → 已查證
    - 其他 → 尚未獨立證實；有矛盾者維持『來源資訊矛盾』
    無法確認獨立性的來源（公告轉載、看不出來源）不算第二個獨立來源（V9）。"""
    if fact.get("conflicting_claims"):
        return "來源資訊矛盾"
    if fact.get("is_financial") and not financial_complete(fact):
        return "尚未獨立證實"  # V8：口徑不完整的數字，即使來自官方也不能標已查證
    srcs = [sources_by_id[s] for s in fact["source_ids"] if s in sources_by_id]
    if any(official_source(s, company) for s in srcs):
        return "已查證"
    independent = {s.get("original_origin_id") or s["source_id"] for s in srcs
                   if s["grade"] in ("A", "B") and s.get("origin") == "own_reporting"}
    return "已查證" if len(independent) >= 2 else "尚未獨立證實"


def financial_complete(fact):
    return all(fact.get(k) not in (None, "") for k in ("value", "unit", "period", "scope"))


def refresh_facts(ev):
    by_id = {s["source_id"]: s for s in ev["sources"]}
    for f in ev["facts"]:
        f["independent_origin_ids"] = sorted({by_id[s]["original_origin_id"] for s in f["source_ids"] if s in by_id
                                              and by_id[s].get("origin") == "own_reporting"})
        f["fact_status"] = fact_status(f, by_id, ev["company"])
        v8 = ("pass" if financial_complete(f) else "fail") if f.get("is_financial") else (
            "pass" if f.get("value") is not None and f.get("unit") else None)
        f["usable_in_calculation"] = bool(f.get("is_financial") and f["fact_status"] == "已查證" and v8 == "pass"
                                          and not f.get("conflicting_claims"))
        f["checks"] = {"V7": "pass", "V8": v8,
                       "V9": "pass", "V10": "fail" if f.get("conflicting_claims") else ("pass" if len(f["source_ids"]) > 1 else None)}
    statuses = [f["fact_status"] for f in ev["facts"]]
    ev["fact_status"] = ("來源資訊矛盾" if "來源資訊矛盾" in statuses else
                         "已查證" if statuses and all(s == "已查證" for s in statuses) else "尚未獨立證實")
    ev["verification"]["corroboration"] = len({s["original_origin_id"] for s in ev["sources"]
                                               if s.get("origin") == "own_reporting"}) or 1


def overlap(a, b):
    """字元雙字組的重疊係數（交集 / 較短的一方），適合比較長短不同的事件對象。"""
    x, y = bigrams(a), bigrams(b)
    if len(x) < 3 or len(y) < 3:
        return 0.0
    return len(x & y) / min(len(x), len(y))


def event_days(value):
    """event_time 可能是 YYYY-MM-DD、區間文字或 null;只取得到的第一個日期。"""
    m = re.search(r"\d{4}-\d{2}-\d{2}", str(value or ""))
    return datetime.fromisoformat(m.group(0)).date() if m else None


def same_event(a, b):
    """E.7.3 事件同一性（v1.2）：a、b 為 {title, object, summary, event_time, published, urls}，同一企業。
    標題或摘要相似只當候選線索；一定要事件對象也相符才合併（T44：不同事件但標題相近不可合併）。
    - 3 天內才比較；同一篇報導拆出的不同事件不合併
    - 兩邊都有事件日期且相差超過 3 天 → 不同事件
    - 標題相近（≥60%）且事件對象相符（≥30%）
    - 或事件對象高度重疊（≥50%）且摘要有共同內容（≥15%）
    - 或摘要高度相近（≥45%）且事件對象有共同內容（≥20%）
    v1.1 中「只有標題＋摘要相近」與「只有摘要相近」即合併的兩條，因未比對事件對象而移除。
    回傳 (是否同一事件, 依據)。"""
    if not (a["published"] and b["published"]) or abs((a["published"] - b["published"]).days) > 3:
        return False, None
    if a["urls"] & b["urls"]:
        return False, None
    da, db = event_days(a.get("event_time")), event_days(b.get("event_time"))
    if da and db and abs((da - db).days) > 3:
        return False, None
    title = similarity(a["title"], b["title"])
    obj = overlap(a["object"], b["object"])
    summ = similarity(a["summary"], b["summary"])
    if title >= 0.6 and obj >= 0.3:
        return True, f"同一企業、標題相近（{title:.0%}）、事件對象相符 {obj:.0%}"
    if obj >= 0.5 and summ >= 0.15:
        return True, f"同一企業、3 天內、事件對象重疊 {obj:.0%}、摘要相近 {summ:.0%}"
    if summ >= 0.45 and obj >= 0.2:
        return True, f"同一企業、3 天內、摘要相近 {summ:.0%}、事件對象有共同內容 {obj:.0%}"
    return False, None


def identity_of(ev):
    return {"title": ev["title"], "object": ev["event_identity"]["object"], "summary": ev["summary"]["zh"],
            "event_time": ev["event_identity"].get("event_time"), "published": parse_dt(ev["published_at"]),
            "urls": {s["url"] for s in ev["sources"]}}


def find_merge(events, company, cand, published):
    """cand：title、action、object、event_time、summary、url。找不到可確認的同一事件就不合併。"""
    me = {"title": cand["title"], "object": cand["object"] or "", "summary": cand.get("summary") or "",
          "event_time": cand.get("event_time"), "published": published, "urls": {cand.get("url")} - {None}}
    for ev in events:
        if ev["company"] != company:
            continue
        ok, basis = same_event(identity_of(ev), me)
        if ok:
            return ev, basis
    return None, None


def drop_unsupported_numbers(result, body):
    """事實的數字必須出現在原文；找不到的事實不採用（T61：AI 虛構不是證據）。回傳剔除數量。"""
    n = 0
    for ev in result.get("events", []):
        keep = [f for f in ev.get("facts", []) if f.get("value") is None or number_in_text(f["value"], body)]
        n += len(ev.get("facts", [])) - len(keep)
        ev["facts"] = keep
    return n


def evidence_origin(ev, source, e):
    """依證據判斷這篇是否轉載（V9）：中央社電頭，或內文草圖與事件內既有來源高度相同。
    回傳 (原始消息編號, 說明) 或 None。AI 的 origin 標記只是輔助，證據優先。"""
    others = ev["sources"] if ev else []
    wire = source.get("wire_origin")
    if wire:
        orig = next((s for s in others if s.get("media") == wire), None)
        oid = orig["original_origin_id"] if orig else f"ORIGIN_WIRE_{wire}_{fingerprint(e['object'] or e['action'])}"
        return oid, f"轉載{wire}稿件（內文電頭）"
    for s in others:
        if sketch_similarity(source.get("sketch"), s.get("sketch")) >= SAME_COPY_MIN:
            return s["original_origin_id"], f"與 {s['media']} 報導內文高度相同（轉載同一稿件）"
    return None


def merge_facts(ev, new_facts, source_id):
    for nf in new_facts:
        same = next((f for f in ev["facts"] if similarity(f["content"]["zh"], nf["zh"]) >= 0.6), None)
        if same is None:
            ev["facts"].append(make_fact(ev, nf, source_id))
            continue
        if source_id not in same["source_ids"]:
            same["source_ids"].append(source_id)
        if (nf["value"] is not None and same.get("value") is not None and nf["unit"] == same.get("unit")
                and nf["period"] == same.get("period") and nf["value"] != same["value"]):
            same.setdefault("conflicting_claims", []).append({"value": nf["value"], "source_ids": [source_id]})


def next_fact_id(ev):
    nums = [int(m.group(1)) for f in ev["facts"] if (m := re.search(r"_F(\d+)$", f.get("fact_id", "")))]
    return f"{ev['id']}_F{max(nums, default=0) + 1:02d}"


def make_fact(ev, nf, source_id):
    return {"fact_id": next_fact_id(ev), "content": {"zh": nf["zh"], "en": nf["en"]}, "topic": ev["topic"],
            "source_ids": [source_id], "independent_origin_ids": [], "fact_status": "尚未獨立證實",
            "value": nf["value"], "unit": nf["unit"], "period": nf["period"], "scope": nf["scope"],
            "is_financial": nf["is_financial"], "checks": {}, "conflicting_claims": [],
            "checked_at": None, "versions_ref": None, "ai_model": None}


# ---------------- 同義事實合併 ----------------
# merge_facts 只用字面相似度判斷重複；不同媒體換句話說的同一件事（如「機場店已達 9 家」與「機場型商場布局 9 家門市」）
# 字面差很多，數字相同的也可能是不同事（兩種便當都賣 89 元），所以交給 AI 判斷意思是否相同。
FACT_DEDUPE_INSTRUCTION = "\n".join([
    "任務：下面是同一則新聞事件整理出的事實清單，每項前面有編號。",
    "找出意思相同、只是寫法不同的事實，分成一組；只有說的是同一件事、同一個數字與對象才算相同。",
    "數字相同但對象不同（例如兩種商品各自的售價）不算相同；一項比另一項多出新資訊時也不算相同。",
    "groups：每組列出 2 個以上的編號，把資訊最完整的那一項放在第一個；沒有重複就回傳空陣列。",
])


def fact_dedupe_schema(ids):
    return {"type": "object", "required": ["groups"],
            "properties": {"groups": {"type": "array", "items": {"type": "array", "minItems": 2,
                                                                  "items": {"enum": ids}}}}}


def fold_facts(ev, groups):
    """把 groups（每組第一個 fact_id 保留）中其餘事實的來源併入保留項後刪除；回傳刪除的 fact_id。"""
    by_id = {f["fact_id"]: f for f in ev["facts"]}
    removed = set()
    for g in groups or []:
        ids = [i for i in dict.fromkeys(g) if i in by_id and i not in removed]
        if len(ids) < 2:
            continue
        keep = by_id[ids[0]]
        for i in ids[1:]:
            other = by_id[i]
            for sid in other["source_ids"]:
                if sid not in keep["source_ids"]:
                    keep["source_ids"].append(sid)
            for c in other.get("conflicting_claims") or []:
                keep.setdefault("conflicting_claims", []).append(c)
            if (other.get("value") is not None and keep.get("value") is not None
                    and other.get("unit") == keep.get("unit") and other["value"] != keep["value"]):
                keep.setdefault("conflicting_claims", []).append({"value": other["value"],
                                                                  "source_ids": list(other["source_ids"])})
            removed.add(i)
    if removed:
        ev["facts"] = [f for f in ev["facts"] if f["fact_id"] not in removed]
        refresh_facts(ev)
    return sorted(removed)


def dedupe_facts(ev, llm):
    """請 AI 找出同一事件內意思相同的事實並合併；少於 2 項不呼叫。回傳刪除的 fact_id。"""
    if len(ev["facts"]) < 2:
        return []
    ids = [f["fact_id"] for f in ev["facts"]]
    data = "\n".join(f"{f['fact_id']}：{f['content']['zh']}" for f in ev["facts"])
    out = llm.generate_json(FACT_DEDUPE_INSTRUCTION, data, fact_dedupe_schema(ids))
    groups = out.get("groups") if isinstance(out, dict) else None
    if not isinstance(groups, list):
        return []
    return fold_facts(ev, [g for g in groups if isinstance(g, list)])


# ---------------- 主流程 ----------------
def quarter_of(dt):
    return f"{dt.year}Q{(dt.month - 1) // 3 + 1}"


def blank_quality():
    return {"news_checked": 0, "news_verified": 0, "news_excluded": 0, "noise_excluded": 0, "news_pending": 0,
            "pending_expired": 0, "technical_warnings": 0, "job_status": None, "company_status": {},
            "exclusion_reasons": {k: 0 for k in ["not_public", "domain_mismatch", "title_mismatch", "date_mismatch",
                                                 "content_unavailable", "unresolved_url", "timeout"]},
            "label_agreement_rate": None}


def run_job(job_name, ctx):
    """ctx：settings、topics、grades、fetcher、llm、now、state、queue、pending、output（現有資料）。
    回傳 dict：report、output、pending、queue、state、stop（是否停損）、candidates。"""
    job = JOBS[job_name]
    s, now, llm = ctx["settings"], ctx["now"], ctx["llm"]
    state = copy.deepcopy(ctx["state"])
    queue = copy.deepcopy(ctx["queue"])
    pending = copy.deepcopy(ctx["pending"])
    output = copy.deepcopy(ctx["output"])
    q = blank_quality()
    warnings, new_ids, new_terms = [], [], []
    limit = s["news"]["max_llm_items_per_run"]
    max_age = timedelta(days=s["news"]["pending_max_age_days"])
    model = s["llm"]["model"]

    known_urls = set()
    if job["mode"] == "events":
        for ev in output:
            known_urls.update(src["url"] for src in ev["sources"])
    else:
        for rec in output:
            known_urls.update(src["url"] for src in rec.get("sources", []))
    known_urls.update(p["url"] for p in pending if p["job_scope"] == job_name)

    # 步驟 4～7：本次新收集的候選報導 → 標題初篩 → 去重 → V1～V5
    bodies = {}
    fresh = []
    for item in queue:
        if job_name not in jobs_for(item, s) or job_name in item.get("done_jobs", []):
            continue
        item.setdefault("done_jobs", []).append(job_name)
        companies = [c for c in item["companies"] if c in job["companies"]] or job["companies"]
        if item["url"] in known_urls:
            continue  # 正常去重，不算查核失敗
        # 重大訊息已依公司代號篩選，企業關聯確定，不做標題初篩（主旨常寫「本公司」而非公司名稱）
        if item.get("kind") != "official" and all(title_noise(item["title"], s, c) for c in companies):
            q["noise_excluded"] += 1
            continue
        if item["grade"] not in ("A", "B", "C"):
            q["news_checked"] += 1
            q["news_excluded"] += 1
            continue
        q["news_checked"] += 1
        res = None
        if item.get("kind") == "official":
            res = official_check(item)
        else:
            for c in companies:
                res = check_source(item, ctx["fetcher"], ctx["grades"], s, c)
                if res["outcome"] != "noise":
                    break
        if res["outcome"] == "exclude":
            q["news_excluded"] += 1
            q["exclusion_reasons"][res["reason"]] = q["exclusion_reasons"].get(res["reason"], 0) + 1
            continue
        if res["outcome"] == "noise":
            q["news_checked"] -= 1  # 雜訊不計入來源查核分母（E.7.7）
            q["noise_excluded"] += 1
            continue
        q["news_verified"] += 1
        rid = "SRC_" + fingerprint(item["url"] + item["title"])
        rec = {"report_id": rid, "company": companies[0], "companies": companies, "job_scope": job_name,
               "media": item["media"], "url": res.get("final_url") or item["url"], "rss_url": item["url"],
               "title": item["title"], "published_at": item["published_at"], "grade": item["grade"],
               "verification": {"status": "verified", "access": "open", "checks": res["checks"]},
               "status": "pending_llm", "processing_stage": "extract",
               "first_pending_at": iso(now), "expires_at": iso(now + max_age), "updated_at": iso(now),
               "versions": {k: VERSIONS[k] for k in ("source_verification_version", "source_grading_version",
                                                      "relevance_version", "pending_version")},
               "ai_model": None, "new_today": True,
               "wire_origin": res.get("wire_origin"), "sketch": res.get("sketch")}
        if item.get("kind") == "official":
            rec.update(kind="official", official_text=item.get("official_text"), fact_date=item.get("fact_date"))
        pending.append(rec)
        known_urls.add(item["url"])
        bodies[rid] = (res["page_title"], res["body"])
        fresh.append(rid)

    # 待處理 45 天到期（不重設起算時間）
    keep = []
    for p in pending:
        if p["job_scope"] == job_name and (parse_dt(p["expires_at"]) or now) <= now:
            q["pending_expired"] += 1
        else:
            keep.append(p)
    pending = keep

    # 步驟 8：挑選本次 AI 處理的報導（當天新聞優先，其餘由最近一天往回，同一天 A、B、C）
    mine = [p for p in pending if p["job_scope"] == job_name]

    def day_key(p):
        d = parse_dt(p["published_at"])
        return d.date().toordinal() if d else 0

    today_new = sorted([p for p in mine if p.get("new_today")], key=lambda p: (GRADE_ORDER[p["grade"]], -day_key(p)))
    older = sorted([p for p in mine if not p.get("new_today")], key=lambda p: (-day_key(p), GRADE_ORDER[p["grade"]]))
    ordered, reps, rest = today_new + older, [], []
    for p in ordered:  # 同組（標題相似、3 天內）先取一篇代表
        dup = any(similarity(p["title"], r["title"]) >= s["news"]["dedupe"]["title_similarity_min"]
                  and abs(day_key(p) - day_key(r)) <= s["news"]["dedupe"]["window_days"] for r in reps)
        (rest if dup else reps).append(p)
    selected = (reps + rest)[:limit]

    llm_stopped = False
    topics = ctx["topics"]
    for p in selected:
        if llm_stopped:
            break
        rid = p["report_id"]
        if rid not in bodies and p.get("kind") == "official":
            bodies[rid] = (p["title"], p.get("official_text") or p["title"])
        if rid not in bodies:  # 舊的待處理報導要重新讀取（內文不存檔）
            item = {"url": p["rss_url"], "title": p["title"], "media": p["media"], "published_at": p["published_at"]}
            res = check_source(item, ctx["fetcher"], ctx["grades"], s, p["company"])
            if res["outcome"] != "pass":
                pending.remove(p)
                if res["outcome"] == "noise":
                    q["noise_excluded"] += 1
                else:
                    q["news_excluded"] += 1
                    q["exclusion_reasons"][res["reason"]] = q["exclusion_reasons"].get(res["reason"], 0) + 1
                continue
            bodies[rid] = (res["page_title"], res["body"])
            p.update(wire_origin=res.get("wire_origin"), sketch=res.get("sketch"))
        title, body = bodies[rid]
        data = f"標題：{title}\n媒體：{p['media']}\n發布時間：{p['published_at']}\n內文：\n{body[:6000]}"
        try:
            if job["mode"] == "events":
                result = llm.generate_json(event_instruction(p["companies"], topics), data,
                                           event_schema(p["companies"], topics))
                validate_events(result, topics)
                dropped = drop_unsupported_numbers(result, body)
                if dropped:
                    warnings.append(f"fact_value_not_in_source {rid}: {dropped} 項事實的數字在原文找不到，不採用")
            else:
                result = llm.generate_json(stores_instruction(job["companies"]), data, stores_schema(job["companies"]))
        except LLMUnavailable as e:
            warnings.append(f"llm_unavailable: {e}；剩餘報導留在待處理檔")
            llm_stopped = True
            break
        except LLMInvalid as e:
            warnings.append(f"llm_invalid {rid}: {e}")
            p["status"], p["processing_stage"], p["updated_at"] = "pending_llm", "extract", iso(now)
            p["ai_model"] = model
            continue

        if not result["relevant"]:
            pending.remove(p)
            q["noise_excluded"] += 1
            continue
        source = {"source_id": rid, "media": p["media"], "url": p["url"], "title": p["title"],
                  "date": (p["published_at"] or "")[:10] or None, "grade": p["grade"],
                  "verification": {"status": "verified", "access": "open", "checks": p["verification"]["checks"]},
                  "processed_at": iso(now), "ai_model": model, "kind": p.get("kind", "rss"),
                  "companies": p.get("companies"), "wire_origin": p.get("wire_origin"), "sketch": p.get("sketch")}
        if job["mode"] == "events":
            if not result["events"]:
                p["status"], p["processing_stage"], p["updated_at"] = "pending_llm", "classify", iso(now)
                warnings.append(f"no_topic {rid}: 七類都無法歸入，留待處理")
                continue
            for e in result["events"]:
                if e["company"] not in job["companies"]:
                    continue
                ev_id = apply_event(output, e, source, p, job, state, now, model)
                if ev_id not in new_ids:
                    new_ids.append(ev_id)
            for t in result.get("new_terms") or []:
                new_terms.append({"term": t["term"], "suggested_topic": t["suggested_topic"], "reason": t["reason"],
                                  "source_ids": [rid], "discovered_at": iso(now), "topics_version": topics["version"],
                                  "status": "proposed"})
        else:
            new_ids.extend(apply_stores(output, result, source, p, job, state, now, model))
        pending.remove(p)

    if job["mode"] == "events" and not llm_stopped:
        for ev in output:
            if ev["id"] not in new_ids or len(ev["facts"]) < 2:
                continue
            try:
                gone = dedupe_facts(ev, llm)
            except LLMUnavailable as e:
                warnings.append(f"llm_unavailable: {e}；同義事實合併改天再做")
                break
            except LLMInvalid as e:
                warnings.append(f"llm_invalid fact_dedupe {ev['id']}: {e}")
                continue
            if gone:
                warnings.append(f"fact_dedupe {ev['id']}: 合併 {len(gone)} 項意思相同的事實（{'、'.join(gone)}）")

    for p in pending:
        p.pop("new_today", None)
    # 佇列：處理過的報導保留網址與 done_jobs 作為去重紀錄（不存內文），收集時滿 45 天才移除

    q["news_pending"] = sum(1 for p in pending if p["job_scope"] == job_name)
    q["technical_warnings"] = len([w for w in warnings if w.startswith("llm_unavailable")])
    for c in job["companies"]:
        q["company_status"][c] = "ok"

    # 自動停損（E.7.7）
    stop = None
    if q["news_checked"] and q["news_excluded"] / q["news_checked"] > s["verification"]["max_exclusion_rate"]:
        stop = "exclusion_rate"
    fault_reasons = q["exclusion_reasons"]["timeout"] + q["exclusion_reasons"]["unresolved_url"]
    fault_day = bool(ctx.get("collect_failed")) or (q["news_checked"] > 0 and fault_reasons == q["news_checked"])
    streak_key = f"{job_name}_fault_streak"
    state[streak_key] = state.get(streak_key, 0) + 1 if fault_day and not q["news_verified"] else 0
    if job_name != "competitor_weekly" and state[streak_key] >= s["verification"]["daily_no_verified_due_to_fault_days"]:
        stop = stop or "fault_days"
    if job_name == "competitor_weekly" and fault_day:
        stop = stop or "weekly_source_fault"
    q["job_status"] = f"stopped_{stop}" if stop else "ok"

    # 涵蓋期間：從上一次成功執行到這次；要在更新 state 之前取，否則 from 會等於 to
    prev_success = state.get("jobs", {}).get(job_name, {}).get("last_success_at") or state.get("news_collect_started")
    if not stop:
        state.setdefault("jobs", {})[job_name] = {"last_success_at": iso(now)}
    report = {"job": job_name, "as_of": now.date().isoformat(), "generated_at": iso(now),
              "covered": {"from": prev_success if prev_success != iso(now) else None, "to": iso(now)},
              "new_ids": new_ids, "llm_calls_reports": len(selected), "warnings": warnings,
              "ai_model": model, "versions": VERSIONS, "quality": q}
    return {"report": report, "output": output, "pending": pending, "queue": queue, "state": state, "stop": stop,
            "new_terms": new_terms, "candidates": len(fresh)}


def apply_event(events, e, source, p, job, state, now, model):
    published = parse_dt(p["published_at"]) or now
    source = dict(source)
    cand = {"title": p["title"], "action": e["action"], "object": e["object"], "event_time": e["event_time"],
            "summary": e["summary_zh"], "url": source["url"]}
    ev, basis = find_merge(events, e["company"], cand, published)
    origin_id = (f"ORIGIN_{e['company']}_ANNOUNCE_{fingerprint(e['object'] or e['action'])}"
                 if e["origin"] == "company_announcement" else f"ORIGIN_{source['source_id']}")
    source.update(origin=e["origin"], original_origin_id=origin_id,
                  original_origin_note={"company_announcement": "內容來自公司公告或新聞稿", "own_reporting": "記者自行採訪",
                                        "unknown": "無法確認原始消息"}[e["origin"]])
    copy_of = evidence_origin(ev, source, e)
    if copy_of:
        source.update(origin="copy", original_origin_id=copy_of[0], original_origin_note=copy_of[1])
    if ev is None:
        seq = state.get(job["seq"], 1)
        state[job["seq"]] = seq + 1
        ev_id = f"{job['prefix']}{seq:04d}"
        ev = {"id": ev_id, "revision_id": f"{ev_id}_REV1", "company": e["company"], "scope":
              "familymart" if e["company"] == FM else "competitor", "companies": [e["company"]],
              "event_identity": {"action": e["action"], "object": e["object"], "event_time": e["event_time"],
                                 "location": e["location"], "merge_basis": "新事件"},
              "event_status": "reported", "ai_model": model, "updated_at": iso(now), "revision_history": [],
              "published_at": iso(published), "event_date": iso(published)[:10], "quarter": quarter_of(published),
              "title": p["title"], "summary": {"zh": e["summary_zh"], "en": e["summary_en"]},
              "media": source["media"], "url": source["url"], "url_resolved": True,
              "citation": f"{source['media']},{iso(published)[:10]},{p['title']}", "grade": source["grade"],
              "topic": e["topic"], "related_topics": e["related_topics"], "topic_versions": VERSIONS,
              "report_count": 0, "topic_method": "llm", "topic_basis": e["topic_basis"], "sentiment": e["sentiment"],
              "bmc_element": e["bmc_element"],
              "activity_period": {"from": e["activity_from"], "to": e["activity_to"]},
              "sources": [], "facts": [],
              "verification": {"status": "verified", "checks": source["verification"]["checks"], "corroboration": 1,
                               "access": "open"},
              "fingerprint": fingerprint(p["title"]), "status": "tagged", "type": "分析推論",
              "added_run_id": now.date().isoformat()}
        events.append(ev)
    else:
        rev = len(ev["revision_history"]) + 2
        change = {"revision_id": f"{ev['id']}_REV{rev}", "change": "add_source", "source_id": source["source_id"],
                  "merge_basis": basis, "updated_at": iso(now), "versions": VERSIONS}
        first = parse_dt(ev["published_at"])
        if first and published < first:  # 更早的合規報導：修正首次日期與季度並留紀錄（S16、T46）
            change.update(previous={"published_at": ev["published_at"], "quarter": ev["quarter"]})
            ev.update(published_at=iso(published), event_date=iso(published)[:10], quarter=quarter_of(published))
        ev["revision_history"].append(change)
        ev["revision_id"] = change["revision_id"]
        ev["event_identity"]["merge_basis"] = basis
        ev["updated_at"] = iso(now)
    if source["source_id"] not in {x["source_id"] for x in ev["sources"]}:
        source["versions_ref"] = ev["revision_id"]
        ev["sources"].append(source)
        ev["report_count"] = len(ev["sources"])
    merge_facts(ev, e["facts"], source["source_id"])
    for f in ev["facts"]:
        f["checked_at"], f["ai_model"] = iso(now), model
        f["versions_ref"] = f["versions_ref"] or ev["revision_id"]
    refresh_facts(ev)
    return ev["id"]


def apply_stores(records, result, source, p, job, state, now, model):
    """competitor_stores.json：每家公司一筆，store_history 保留每個統計基準日的快照，不覆寫歷史。"""
    source = dict(source, origin=result["origin"])
    ids = []

    def rec_for(company):
        rec = next((r for r in records if r["company"] == company), None)
        if rec is None:
            rec = {"company": company, "store_count": None, "as_of_date": None, "count_basis": None,
                   "store_fact_status": None, "store_source_ids": [], "store_history": [], "alliances": [],
                   "sources": [], "updated_at": iso(now), "versions": VERSIONS}
            records.append(rec)
        if source["source_id"] not in {x["source_id"] for x in rec["sources"]}:
            rec["sources"].append(source)
        rec["updated_at"] = iso(now)
        return rec

    for sc in result["store_counts"]:
        if sc["store_count"] is None:
            continue
        rec = rec_for(sc["company"])
        status = "已查證" if official_source(source, sc["company"]) else "尚未獨立證實"
        snap = {"store_count": sc["store_count"], "as_of_date": sc["as_of_date"], "count_basis": sc["count_basis"],
                "source_ids": [source["source_id"]], "fact_status": status, "recorded_at": iso(now), "ai_model": model}
        same = next((h for h in rec["store_history"] if h["as_of_date"] == sc["as_of_date"]
                     and h["count_basis"] == sc["count_basis"] and sc["as_of_date"]), None)
        if same and same["store_count"] != sc["store_count"]:
            same["fact_status"] = snap["fact_status"] = "來源資訊矛盾"
            same.setdefault("conflicting_claims", []).append({"store_count": sc["store_count"], "source_ids": [source["source_id"]]})
        elif same:
            same["source_ids"].append(source["source_id"])
        else:
            rec["store_history"].append(snap)
        dated = [h for h in rec["store_history"] if h["as_of_date"]]
        if dated:  # 對外顯示最新且有統計基準日的一筆；沒有基準日的不拿來比較
            latest = max(dated, key=lambda h: h["as_of_date"])
            rec.update(store_count=latest["store_count"], as_of_date=latest["as_of_date"],
                       count_basis=latest["count_basis"], store_fact_status=latest["fact_status"],
                       store_source_ids=latest["source_ids"])
    for pt in result["partnerships"]:
        rec = rec_for(pt["company"])
        dup = next((a for a in rec["alliances"] if similarity(a["partner"], pt["partner"]) >= 0.6
                    and similarity(a["summary"]["zh"], pt["summary_zh"]) >= 0.4), None)
        if dup:
            if source["source_id"] not in dup["source_ids"]:
                dup["source_ids"].append(source["source_id"])
            continue
        seq = state.get(job["seq"], 1)
        state[job["seq"]] = seq + 1
        pid = f"{job['prefix']}{seq:04d}"
        rec["alliances"].insert(0, {"event_id": pid, "partner": pt["partner"],
                                    "summary": {"zh": pt["summary_zh"], "en": pt["summary_en"]},
                                    "valid_from": pt["valid_from"], "valid_to": pt["valid_to"],
                                    "published_at": p["published_at"], "source_ids": [source["source_id"]],
                                    "fact_status": "已查證" if official_source(source, pt["company"]) else "尚未獨立證實",
                                    "versions": VERSIONS, "ai_model": model})
        ids.append(pid)
    return ids


def consolidate(events):
    """把已存的事件依 same_event 重新合併（同一事件不同媒體報導合成一則），回傳 (新清單, 合併紀錄)。
    保留最早發布的一則（同時間取編號小者）作為主事件，其他事件的來源與事實併入並記錄 merged_ids。"""
    n = len(events)
    parent = list(range(n))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    ids = [identity_of(e) for e in events]
    basis = {}
    for i in range(n):
        for j in range(i + 1, n):
            if events[i]["company"] != events[j]["company"]:
                continue
            ok, why = same_event(ids[i], ids[j])
            if ok:
                ri, rj = root(i), root(j)
                if ri != rj:
                    parent[rj] = ri
                    basis[(i, j)] = why
    groups = {}
    for i in range(n):
        groups.setdefault(root(i), []).append(i)
    keep, log = [], []
    for members in groups.values():
        members.sort(key=lambda i: (events[i]["published_at"], events[i]["id"]))
        main = copy.deepcopy(events[members[0]])
        merged = []
        for i in members[1:]:
            other = events[i]
            merged.append(other["id"])
            for src in other["sources"]:
                if src["source_id"] not in {x["source_id"] for x in main["sources"]}:
                    main["sources"].append(dict(src, versions_ref=None))
            for f in other["facts"]:
                same = next((x for x in main["facts"] if similarity(x["content"]["zh"], f["content"]["zh"]) >= 0.6), None)
                if same is None:
                    nf = copy.deepcopy(f)
                    nf["fact_id"] = next_fact_id(main)
                    main["facts"].append(nf)
                else:
                    for sid in f["source_ids"]:
                        if sid not in same["source_ids"]:
                            same["source_ids"].append(sid)
            if other["topic"] != main["topic"] and other["topic"] not in main["related_topics"]:
                main["related_topics"].append(other["topic"])
        if merged:
            # 主要主題取多數（同票取最早發布者），其餘主題列為相關主題
            votes = {}
            for i in members:
                votes.setdefault(events[i]["topic"], []).append(i)
            top = min(votes.items(), key=lambda kv: (-len(kv[1]), members.index(kv[1][0])))[1][0]
            if events[top]["topic"] != main["topic"]:
                main["related_topics"] = [t for t in main["related_topics"] if t != events[top]["topic"]]
                if main["topic"] not in main["related_topics"]:
                    main["related_topics"].append(main["topic"])
                main.update(topic=events[top]["topic"], bmc_element=events[top]["bmc_element"],
                            topic_basis=events[top]["topic_basis"])
                for f in main["facts"]:
                    f["topic"] = main["topic"]
            why = "；".join(sorted({b for (i, j), b in basis.items() if i in members and j in members}))
            rev = len(main["revision_history"]) + 2
            main["revision_history"].append({"revision_id": f"{main['id']}_REV{rev}", "change": "merge_events",
                                             "merged_ids": merged, "merge_basis": why, "versions": VERSIONS})
            main["revision_id"] = f"{main['id']}_REV{rev}"
            main["merged_ids"] = sorted(set(main.get("merged_ids", []) + merged))
            main["event_identity"]["merge_basis"] = why
            main["report_count"] = len(main["sources"])
            refresh_facts(main)
            log.append({"kept": main["id"], "merged": merged, "basis": why})
        keep.append((members[0], main))
    keep.sort(key=lambda x: x[0])  # 維持原本的排列順序
    return [e for _, e in keep], log
