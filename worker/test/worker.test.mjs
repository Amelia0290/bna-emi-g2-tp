// 本機測試：node --test worker/test  （假的 KV、限流與資料檔，不連網）
import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { recentNewsBmc, latestFocus, latestStock, profitQuality } from "../src/index.js";

const NOW = "2026-12-16T10:00:00+08:00";
const ev = (id, company, date, topic, bmc, extra = {}) => ({
  id, company, published_at: `${date}T09:00:00+08:00`, updated_at: `${date}T09:00:00+08:00`, topic, bmc_element: bmc,
  status: "tagged", fact_status: "已查證", url: `https://www.ettoday.net/news/${id}`, title: id,
  summary: { zh: `${company}的事件 ${id}`, en: `event ${id}` }, ...extra
});
const NEWS = [
  ev("NEWS_0001", "全家便利商店", "2026-12-10", "N4", "Customer Relationships"),
  ev("NEWS_0002", "全家便利商店", "2026-12-01", "N3", "Value Propositions", { fact_status: "尚未獨立證實" }),
  ev("NEWS_0003", "全家便利商店", "2026-11-20", "N7", null),
  ev("NEWS_0004", "全家便利商店", "2026-11-01", "N4", "Customer Relationships"), // 前 30 天
  ev("NEWS_0005", "全家便利商店", "2026-12-12", "N3", "Value Propositions", { status: "needs_review" })
];
const RIVALS = [
  ev("COMP_0001", "統一超商", "2026-12-14", "N3", "Value Propositions"),
  ev("COMP_0002", "萊爾富", "2026-12-02", "N2", "Channels")
];
const STOCK = [
  { date: "2026-12-15", close: 188, change: -1, verification: { status: "verified" } },
  { date: "2026-12-16", close: 189.5, change: 1.5, verification: { status: "verified" } },
  { date: "2026-12-17", close: 999, change: 0, verification: { status: "verified" } } // 晚於抓取日，不採用
];
const STATE = { last_success_at: "2026-12-16T21:00:00+08:00" };

test("recent_news_bmc groups last 30 days by BMC", () => {
  const r = recentNewsBmc(NEWS, "zh", NOW);
  assert.deepEqual(r.coverage, { from: "2026-11-17", to: "2026-12-16" });
  assert.equal(r.metrics.length, 3);
  const cr = r.metrics.find((m) => m.name.startsWith("Customer Relationships"));
  assert.equal(cr.current, 1);
  assert.equal(cr.previous, 1);
  assert.ok(r.metrics.some((m) => m.name.startsWith("未對應 BMC")));
  assert.deepEqual(r.bmc_elements.sort(), ["Customer Relationships", "Value Propositions"]);
  assert.equal(r.sources[0].id, "NEWS_0001");
  assert.equal(r.context.events_with_unverified_facts, 1);
  assert.equal(r.type, "分析推論");
});

test("recent_news_bmc fills the nine-block grid", () => {
  const r = recentNewsBmc(NEWS, "zh", NOW);
  assert.equal(r.grid.cells.length, 9);
  assert.deepEqual(r.grid.cells.map((c) => c.element), ["Key Partnerships", "Key Activities", "Key Resources",
    "Value Propositions", "Customer Relationships", "Channels", "Customer Segments", "Cost Structure", "Revenue Streams"]);
  const cr = r.grid.cells.find((c) => c.element === "Customer Relationships");
  assert.equal(cr.name, "顧客關係");
  assert.equal(cr.count, 1);
  assert.equal(cr.previous, 1);
  assert.deepEqual(cr.events[0], { id: "NEWS_0001", date: "2026-12-10", title: "NEWS_0001", url: "https://www.ettoday.net/news/NEWS_0001",
    media: null, topic: "會員與數位服務", fact_status: "已查證" });
  assert.equal(r.grid.cells.find((c) => c.element === "Channels").count, 0);
  assert.deepEqual(r.grid.cells.find((c) => c.element === "Channels").events, []);
  assert.deepEqual(r.grid.unmapped.map((e) => e.id), ["NEWS_0003"]);
  const en = recentNewsBmc(NEWS, "en", NOW).grid;
  assert.equal(en.cells[3].name, "Value Propositions");
  assert.equal(en.cells[3].events[0].title, "event NEWS_0002");
});

test("recent_news_bmc no data", () => {
  assert.equal(recentNewsBmc([], "zh", NOW), null);
  assert.equal(recentNewsBmc([ev("N", "全家便利商店", "2026-10-01", "N3", "Value Propositions")], "en", NOW), null);
});

test("latest_focus widens to 7 days, splits FamilyMart and rivals, dedupes, adds stock", () => {
  const dup = ev("COMP_0009", "統一超商", "2026-12-14", "N3", "Value Propositions", { url: "https://www.ettoday.net/news/COMP_0001" });
  const r = latestFocus(NEWS, [...RIVALS, dup], STOCK, STATE, "zh", NOW);
  assert.deepEqual(r.coverage, { from: "2026-12-10", to: "2026-12-16" }, "近 3 天不足 3 則，放寬到 7 天");
  assert.deepEqual(r.focus.items.map((i) => i.id), ["NEWS_0001"], "全家焦點只放全家");
  assert.deepEqual(r.focus.rivals.map((g) => [g.key, g.total, g.items.map((i) => i.id)]), [["統一超商", 1, ["COMP_0001"]]],
    "同業只列有事件的公司（萊爾富不在期間內就不出現），重複報導合併");
  assert.deepEqual(r.focus.stock, { date: "2026-12-16", close: 189.5, change: 1.5, source: null, source_url: null });
  assert.deepEqual(r.metrics.map((m) => m.current), [1, 1, 189.5]);
  assert.equal(r.context.familymart_events.length, 1);
  assert.equal(r.context.competitor_events.length, 1);
  const onlyRival = latestFocus([], RIVALS, [], STATE, "en", NOW);
  assert.deepEqual(onlyRival.focus.items, []);
  assert.equal(onlyRival.focus.rivals[0].company, "7-ELEVEN");
  const many = [1, 2, 3, 4, 5].map((n) => ev("COMP_02" + n, "統一超商", "2026-12-1" + n, "N3", "Value Propositions"));
  const m = latestFocus([], many, [], STATE, "zh", NOW);
  assert.equal(m.focus.rivals[0].items.length, 5, "網頁拿到全部同業事件");
  assert.equal(m.context.competitor_events.length, 3, "AI 摘要每家只看前 3 則");
  const three = [1, 2, 3].map((n) => ev("NEWS_01" + n, "全家便利商店", "2026-12-1" + (3 + n), "N3", "Value Propositions"));
  assert.equal(latestFocus(three, [], [], STATE, "en", NOW).coverage.from, "2026-12-14", "滿 3 則就用近 3 天");
  assert.equal(latestFocus(three, [], [], STATE, "en", NOW).focus.items[0].company, "FamilyMart");
  assert.equal(latestFocus([], [], [], null, "zh", NOW), null);
});

function env(files, llmText = "近 30 天的事件集中在顧客關係與價值主張。") {
  const kv = new Map();
  globalThis.fetch = async (url, opts) => {
    if (String(url).includes("generativelanguage")) {
      const body = JSON.parse(opts.body);
      assert.match(body.contents[0].parts[0].text, /<data>/);
      assert.doesNotMatch(body.contents[0].parts[0].text, /cells|unmapped/, "九宮格不送進 AI 提示");
      return new Response(JSON.stringify({ candidates: [{ content: { parts: [{ text: llmText }] } }] }));
    }
    const name = String(url).split("/data/")[1];
    return name in files ? new Response(JSON.stringify(files[name])) : new Response("nf", { status: 404 });
  };
  return {
    ALLOWED_ORIGIN: "https://hongcherry405-web.github.io", SITE_BASE_URL: "https://site.example", GEMINI_MODEL: "m",
    LLM_API_KEY: "test", DAILY_TOTAL_LIMIT: "100",
    IP_LIMITER: { limit: async () => ({ success: true }) },
    COUNTER: { get: async (k) => kv.get(k) ?? null, put: async (k, v) => kv.set(k, v) }, kv
  };
}
const ask = (e, task, lang = "zh") => worker.fetch(new Request("https://w.example/api/analyze", {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ task, lang }) }), e);

test("endpoint answers both news tasks", async () => {
  const e = env({ "auto_news.json": NEWS, "competitor_news.json": RIVALS, "auto_stock_5903.json": STOCK, "state.json": STATE });
  let r = await (await ask(e, "recent_news_bmc")).json();
  assert.equal(r.status, "ok");
  assert.equal(r.question, "近 30 天的動作影響 BMC 哪一格？");
  assert.equal(r.context, undefined, "內部資料不回傳");
  assert.equal(r.grid, undefined);
  assert.equal(r.bmc_grid.cells.length, 9, "九宮格回傳給網頁");
  r = await (await ask(e, "latest_focus")).json();
  assert.equal(r.status, "ok");
  assert.equal(r.question, "最新焦點：今天有什麼重要訊息？");
  assert.equal(r.bmc_grid, undefined);
  assert.equal(r.focus.items[0].id, "NEWS_0001", "焦點清單回傳給網頁");
  assert.equal(r.context, undefined);
  assert.equal((await (await ask(e, "competitor_compare")).json()).status, "invalid_task", "第三題已移除");
  const e2 = env({ "auto_news.json": NEWS, "competitor_news.json": RIVALS, "auto_stock_5903.json": STOCK, "state.json": STATE }, "今日摘要：全家今天推出新品。");
  assert.equal((await (await ask(e2, "latest_focus")).json()).answer, "全家今天推出新品。", "開頭重複的標題會拿掉");
  assert.equal(e.kv.get("count:2026-12-16") ?? [...e.kv.values()][0], "2");
});

// 第二題：財務資料（千元）。ytd 為累計，single 為單季
const fin = (year, season, ytd, single = ytd) => ({
  period: `${year}Q${season}`, year, season, verification: { status: "verified" }, fetched_at: "2026-12-16T23:30:00+08:00",
  source_url: "https://mopsov.twse.com.tw/mops/web/t164sb04",
  ytd: { revenue: ytd[0], gross_profit: ytd[1], operating_income: ytd[2] },
  single: { revenue: single[0], gross_profit: single[1], operating_income: single[2] }
});
const FIN = [
  fin(2025, 3, [81222081, 29717421, 1454424], [28499647, 10482971, 582664]),
  fin(2026, 3, [86534716, 30869491, 1487757], [29548586, 10773274, 633823]),
  { ...fin(2026, 4, [1, 1, 1]), verification: { status: "pending" } } // 未查證，不採用
];

test("profit_quality gives a fixed verdict with YTD and quarter tables", () => {
  const r = profitQuality(FIN, "zh");
  assert.equal(r.verdict.code, "partly");
  assert.equal(r.verdict.label, "部分有");
  assert.match(r.verdict.rule, /^判斷方式/);
  assert.deepEqual(r.coverage, { from: "2026-01-01", to: "2026-09-30" });
  const [ytd, q] = r.tables;
  assert.equal(ytd.title, "前三季累計");
  assert.deepEqual(ytd.columns, ["2026 前三季", "2025 前三季"]);
  assert.deepEqual(ytd.rows.map((x) => [x.name, x.current, x.previous, x.change]), [
    ["營業收入", 86535, 81222, 6.54], ["營業毛利", 30869, 29717, 3.88], ["營業利益", 1488, 1454, 2.29],
    ["毛利率", 35.67, 36.59, -0.92], ["營業利益率", 1.72, 1.79, -0.07]
  ]);
  assert.equal(q.title, "單季：第三季");
  assert.equal(q.rows[4].change, 0.11, "差異用表內四捨五入後的數字計算");
  assert.equal(r.sources[0].id, "公開資訊觀測站 2026Q3");
  assert.equal(profitQuality(FIN, "en").verdict.label, "Partly");
});

test("profit_quality verdict rules", () => {
  const v = (cur) => profitQuality([fin(2025, 2, [100, 30, 10]), fin(2026, 2, cur)], "zh").verdict.code;
  assert.equal(v([110, 34, 12]), "yes", "營業利益成長、營業利益率上升");
  assert.equal(v([110, 33, 10.5]), "partly", "營業利益成長、營業利益率下降");
  assert.equal(v([110, 30, 9]), "no", "營業利益減少");
  assert.equal(v([95, 30, 11]), "no_growth", "營收沒有成長");
  assert.equal(profitQuality([fin(2026, 1, [110, 33, 11])], "zh"), null, "沒有去年同期");
  assert.equal(profitQuality([fin(2025, 1, [100, 30, 10]), fin(2026, 1, [110, 33, 11])], "zh").tables.length, 1, "第一季不另列單季表");
});

test("endpoint profit_quality sends verdict and tables to the AI", async () => {
  const e = env({ "auto_financials_5903.json": FIN }, "部分有。營收年增 6.54%，營業利益增加 2.29%。");
  let prompt = null;
  const base = globalThis.fetch;
  globalThis.fetch = async (url, opts) => { if (String(url).includes("generativelanguage")) prompt = JSON.parse(opts.body); return base(url, opts); };
  const r = await (await ask(e, "profit_quality")).json();
  assert.equal(r.status, "ok");
  assert.equal(r.verdict.label, "部分有");
  assert.equal(r.tables.length, 2);
  assert.equal(r.metrics, undefined);
  const data = JSON.parse(prompt.contents[0].parts[0].text.match(/<data>(.*)<\/data>/s)[1]);
  assert.deepEqual(data.verdict, { label: "部分有" }, "判斷規則不送進 AI");
  assert.equal(data.tables[0].rows[2].change, 2.29);
  assert.match(prompt.systemInstruction.parts[0].text, /verdict\.label，開頭不要再寫/);
});

test("endpoint no_data, causal answer, rate limit", async () => {
  let e = env({});
  assert.equal((await (await ask(e, "recent_news_bmc")).json()).status, "no_data");
  assert.equal(e.kv.size, 0, "沒有資料不計入每日次數");
  e = env({ "auto_news.json": NEWS }, "會員事件增加導致營收成長。");
  assert.equal((await (await ask(e, "recent_news_bmc", "zh")).json()).status, "llm_unavailable");
  e = env({ "auto_news.json": NEWS });
  e.IP_LIMITER = { limit: async () => ({ success: false }) };
  assert.equal((await ask(e, "recent_news_bmc")).status, 429);
});


const TPEX = (rows) => ({ stat: "ok", tables: [{ fields: ["日 期", "成交張數", "成交仟元", "開盤", "最高", "最低", "收盤", "漲跌", "筆數"], data: rows }] });
const stockFetch = (byMonth) => { const calls = []; globalThis.fetch = async (url) => {
  calls.push(String(url)); const m = String(url).match(/date=(\d{4})\/(\d{2})/); const k = m && `${m[1]}-${m[2]}`;
  return new Response(JSON.stringify(byMonth[k] ?? { stat: "ok", tables: [{ fields: TPEX([]).tables[0].fields, data: [] }] }));
}; return calls; };

test("latestStock picks the newest valid day and converts units", async () => {
  stockFetch({ "2026-12": TPEX([["115/12/16", "19", "3,592", "189.50", "189.50", "187.00", "189.50", "1.00", "80"],
    ["115/12/17", "38", "7,088", "189.50", "189.50", "186.00", "186.50", "-3.00", "509"]]) });
  const r = await latestStock("2026-12-17");
  assert.equal(r.date, "2026-12-17");
  assert.equal(r.close, 186.5);
  assert.equal(r.change, -3);
  assert.equal(r.volume_shares, 38000);
  assert.equal(r.turnover_twd, 7088000);
});

test("latestStock reads TPEx's current volume field name (成交仟股)", async () => {
  const rows = [["115/12/17", "38", "7,088", "189.50", "189.50", "186.00", "186.50", "-3.00", "509"]];
  const fields = TPEX([]).tables[0].fields.map((f) => (f === "成交張數" ? "成交仟股" : f));
  stockFetch({ "2026-12": { stat: "ok", tables: [{ fields, data: rows }] } });
  const r = await latestStock("2026-12-17");
  assert.equal(r.date, "2026-12-17");
  assert.equal(r.open, 189.5);
  assert.equal(r.volume_shares, 38000);
});

test("latestStock falls back to last month and skips bad rows", async () => {
  const calls = stockFetch({ "2026-12": TPEX([]), "2026-11": TPEX([["115/11/30", "10", "1,000", "100", "99", "98", "100", "0", "1"],
    ["115/11/27", "10", "1,000", "100", "101", "99", "100", "0", "1"]]) });
  const r = await latestStock("2026-12-01");
  assert.equal(calls.filter((u) => u.includes("tradingStock")).length, 2);
  assert.equal(r.date, "2026-11-27", "最高價低於開盤的那天不採用");
});

test("stock endpoint: ok, method check, source error", async () => {
  const e = env({});
  stockFetch({ "2026-12": TPEX([["115/12/17", "38", "7,088", "189.50", "189.50", "186.00", "186.50", "-3.00", "509"]]) });
  const get = () => worker.fetch(new Request("https://w.example/api/stock"), e);
  const res = await get();
  assert.equal(res.headers.get("Access-Control-Allow-Origin"), "https://hongcherry405-web.github.io");
  const body = await res.json();
  assert.equal(body.status, "ok");
  assert.equal(body.record.live, true);
  assert.equal((await worker.fetch(new Request("https://w.example/api/stock", { method: "POST" }), e)).status, 405);
  globalThis.fetch = async () => new Response("down", { status: 503 });
  assert.equal((await get()).status, 502);
});

test("latestStock falls back to TPEx open data when the per-stock page is blocked", async () => {
  globalThis.fetch = async (url) => {
    if (String(url).includes("tradingStock")) throw new TypeError("Too many redirects.");
    return new Response('[{"Date":"1151217","SecuritiesCompanyCode":"5902","Close":"1.00"},' +
      '{"Date":"1151217","SecuritiesCompanyCode":"5903","CompanyName":"全家","Close":"186.50","Change":"-3.00 ","Open":"189.50",' +
      '"High":"189.50","Low":"186.00","TradingShares":"37808","TransactionAmount":"7088179"}]');
  };
  const r = await latestStock("2026-12-17");
  assert.equal(r.date, "2026-12-17");
  assert.equal(r.close, 186.5);
  assert.equal(r.volume_shares, 37808);
  assert.equal(r.source, "櫃買中心開放資料");
});

test("latestStock uses TWSE MIS when TPEx blocks both pages", async () => {
  globalThis.fetch = async (url) => {
    if (String(url).includes("tpex.org.tw")) throw new TypeError("Too many redirects.");
    return new Response(JSON.stringify({ msgArray: [{ c: "5903", d: "20261217", z: "-", pz: "186.5000", o: "189.5000",
      h: "189.5000", l: "186.0000", y: "189.5000", v: "35" }] }));
  };
  const r = await latestStock("2026-12-17");
  assert.equal(r.close, 186.5);
  assert.equal(r.change, -3);
  assert.equal(r.volume_shares, 35000);
  assert.equal(r.source, "證交所基本市況報導");
});
