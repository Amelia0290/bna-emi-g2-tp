// 「重新整理」按鈕觸發 GitHub 股價排程。node --test worker/test （假的 KV 與 GitHub，不連網）
import { test } from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import { requestStockRefresh, marketBlock, taipeiClock, COOLDOWN_SECONDS } from "../src/refresh.js";

const at = (iso) => Date.parse(iso);
const STOCK = [{ date: "2026-12-17" }, { date: "2026-12-16" }];
const HOLIDAYS = [{ date: "2026-12-25", name: "行憲紀念日" }];

function setup({ token = "t", stock = STOCK, ghStatus = 204 } = {}) {
  const kv = new Map(), calls = [];
  const env = {
    GITHUB_TOKEN: token, GITHUB_REPO: "o/r",
    COUNTER: { get: async (k) => kv.get(k) ?? null, put: async (k, v) => kv.set(k, v) }
  };
  const loadData = async (_env, name) => ({ "auto_stock_5903.json": stock, "market_holidays_tw.json": HOLIDAYS })[name] ?? null;
  globalThis.fetch = async (url, opts) => { calls.push({ url: String(url), opts }); return new Response(null, { status: ghStatus }); };
  return { env, loadData, calls, kv };
}

test("taipeiClock and marketBlock follow Taipei time and TWSE holidays", () => {
  assert.deepEqual(taipeiClock(at("2026-12-18T05:40:00Z")), { day: "2026-12-18", minutes: 13 * 60 + 40, dow: 5 });
  assert.equal(marketBlock(taipeiClock(at("2026-12-18T10:00:00+08:00")), HOLIDAYS), "before_close");
  assert.equal(marketBlock(taipeiClock(at("2026-12-19T15:00:00+08:00")), HOLIDAYS), "market_closed");
  assert.equal(marketBlock(taipeiClock(at("2026-12-25T15:00:00+08:00")), HOLIDAYS), "market_closed");
  assert.equal(marketBlock(taipeiClock(at("2026-12-18T13:30:00+08:00")), HOLIDAYS), null);
});

test("dispatches the stock workflow after the close, then cools down", async () => {
  const { env, loadData, calls } = setup();
  const now = at("2026-12-18T14:10:00+08:00");
  assert.deepEqual(await requestStockRefresh(env, loadData, now), { status: "dispatched", latest: "2026-12-17" });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "https://api.github.com/repos/o/r/actions/workflows/stock.yml/dispatches");
  assert.equal(calls[0].opts.headers.Authorization, "Bearer t");
  assert.deepEqual(JSON.parse(calls[0].opts.body), { ref: "main" });

  const again = await requestStockRefresh(env, loadData, now + 60_000);
  assert.equal(again.status, "cooldown");
  assert.equal(again.retry_after, COOLDOWN_SECONDS - 60);
  assert.equal(calls.length, 1, "冷卻中不再觸發");
  assert.equal((await requestStockRefresh(env, loadData, now + COOLDOWN_SECONDS * 1000)).status, "dispatched");
});

test("does not dispatch when data is current, market is open or closed, or no token", async () => {
  let s = setup({ stock: [{ date: "2026-12-18" }] });
  assert.equal((await requestStockRefresh(s.env, s.loadData, at("2026-12-18T15:00:00+08:00"))).status, "up_to_date");
  s = setup();
  assert.equal((await requestStockRefresh(s.env, s.loadData, at("2026-12-18T11:00:00+08:00"))).status, "before_close");
  assert.equal((await requestStockRefresh(s.env, s.loadData, at("2026-12-25T15:00:00+08:00"))).status, "market_closed");
  assert.equal(s.calls.length, 0);
  s = setup({ token: "" });
  assert.equal((await requestStockRefresh(s.env, s.loadData, at("2026-12-18T15:00:00+08:00"))).status, "not_configured");
  assert.equal(s.calls.length, 0);
});

test("a failed dispatch is reported and does not start the cooldown", async () => {
  const s = setup({ ghStatus: 401 });
  const now = at("2026-12-18T15:00:00+08:00");
  assert.equal((await requestStockRefresh(s.env, s.loadData, now)).status, "dispatch_failed");
  assert.equal(s.kv.size, 0);
});

test("refresh endpoint: POST only, CORS, rate limit", async () => {
  const kv = new Map();
  const e = {
    ALLOWED_ORIGIN: "https://hongcherry405-web.github.io", SITE_BASE_URL: "https://site", GITHUB_TOKEN: "", GITHUB_REPO: "o/r",
    COUNTER: { get: async (k) => kv.get(k) ?? null, put: async (k, v) => kv.set(k, v) },
    IP_LIMITER: { limit: async () => ({ success: true }) }
  };
  globalThis.fetch = async () => new Response("[]");
  const url = "https://w.example/api/stock/refresh";
  assert.equal((await worker.fetch(new Request(url), e)).status, 405);
  const res = await worker.fetch(new Request(url, { method: "POST" }), e);
  assert.equal(res.headers.get("Access-Control-Allow-Origin"), "https://hongcherry405-web.github.io");
  assert.ok(["not_configured", "before_close", "market_closed", "up_to_date"].includes((await res.json()).status));
  e.IP_LIMITER.limit = async () => ({ success: false });
  assert.equal((await worker.fetch(new Request(url, { method: "POST" }), e)).status, 429);
});
