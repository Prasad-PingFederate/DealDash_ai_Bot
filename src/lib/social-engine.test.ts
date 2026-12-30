import assert from "node:assert/strict";
import test from "node:test";

import {
  buildPlan,
  captionFor,
  isMobileHandset,
  pickDeal,
  shouldCapture,
  type Deal,
} from "./social-engine.ts";

const phone: Deal = {
  asin: "PHONE1",
  title: "Apple iPhone 15 (128 GB) - Black",
  category: "Mobiles & Accessories",
  effective_price: 57999,
  mrp: 79900,
  effective_discount_pct: 27,
  buy_confidence: 95,
};

const buds: Deal = {
  asin: "BUDS1",
  title: "OnePlus Nord Buds 2 TWS in Ear Earbuds",
  category: "Mobiles & Accessories",
  effective_price: 2199,
  mrp: 3299,
  effective_discount_pct: 33,
  buy_confidence: 90,
};

const dove: Deal = {
  asin: "DOVE1",
  title: "Dove Refreshing Body Wash 1 Litre",
  category: "Personal Care & Grocery",
  effective_price: 389,
  mrp: 799,
  effective_discount_pct: 51,
  buy_confidence: 95,
  image_url: "https://example.com/dove.jpg",
};

const atta: Deal = {
  asin: "ATTA1",
  title: "Aashirvaad Superior MP Sharbati Whole Wheat Atta 5kg",
  category: "Personal Care & Grocery",
  effective_price: 289,
  mrp: 345,
  effective_discount_pct: 16,
  buy_confidence: 80,
};

const puma: Deal = {
  asin: "PUMA1",
  title: "Puma Unisex Smashic Casual Sneakers",
  category: "Fashion & Footwear",
  effective_price: 1899,
  mrp: 4499,
  effective_discount_pct: 58,
  buy_confidence: 95,
};

const kettle: Deal = {
  asin: "KETTLE1",
  title: "Pigeon 1.5 Litre Stainless Steel Electric Kettle",
  category: "Home & Kitchen",
  effective_price: 599,
  mrp: 1245,
  effective_discount_pct: 52,
  buy_confidence: 91,
};

test("phones are handsets and earbuds are not", () => {
  assert.equal(isMobileHandset(phone), true);
  assert.equal(isMobileHandset({ title: "Samsung Galaxy S23 FE 5G (8GB, 128GB Storage)" }), true);
  assert.equal(isMobileHandset(buds), false);
  assert.equal(isMobileHandset({ title: "Apple MacBook Air Laptop 8GB RAM" }), false);
});

test("mobiles category is never captured", () => {
  assert.equal(shouldCapture(phone), false);
  assert.equal(shouldCapture(buds), false);
  assert.equal(shouldCapture(dove), true);
});

test("daily plan has no mobile affiliate links", () => {
  const plan = buildPlan([phone, buds, dove, atta, puma, kettle], new Date("2026-11-01T07:00:00Z"));
  const blob = JSON.stringify(plan);
  assert.equal(blob.includes("PHONE1"), false);
  assert.equal(blob.includes("BUDS1"), false);
  assert.equal(blob.includes("dammaiprasad-21"), true);
  assert.equal(plan.slots.find((slot) => slot.id === "beauty")?.deal?.asin, "DOVE1");
  assert.equal(plan.slots.find((slot) => slot.id === "fashion")?.deal?.asin, "PUMA1");
  assert.equal(plan.slots.find((slot) => slot.id === "kitchen")?.deal?.asin, "KETTLE1");
  const x = plan.slots[0]?.posts.find((post) => post.channel === "x");
  assert.ok(x);
  assert.ok(x.text.length <= 280);
  assert.match(x.text, /ascsubtag=bb-x/);
  assert.match(plan.slots[0]?.posts.find((post) => post.channel === "telegram")?.text ?? "", /ascsubtag=bb-tg/);
  assert.equal(plan.slots[0]?.posts.find((post) => post.channel === "whatsapp")?.delivery, "copy");
});

test("pick rotates and stays off phones", () => {
  const second: Deal = { ...dove, asin: "NIVEA1", title: "Nivea Men Active Clean Shower Gel" };
  const first = pickDeal([phone, dove, second], "beauty", new Date("2026-01-01T07:00:00Z"));
  const later = pickDeal([phone, dove, second], "beauty", new Date("2026-01-02T07:00:00Z"));
  assert.notEqual(first?.asin, "PHONE1");
  assert.ok(first && later);
  assert.notEqual(first.asin, later.asin);
});

test("caption adds follow links only when they are provided", () => {
  const plain = captionFor(dove, "telegram");
  assert.equal(plain.includes("t.me"), false);
  const linked = captionFor(dove, "telegram", { telegram: "https://t.me/example" });
  assert.match(linked, /Telegram https:\/\/t\.me\/example/);
});

test("a price is posted only when it was read on Amazon in the last 24 hours", () => {
  const now = Date.now() / 1000;
  for (const channel of ["telegram", "x", "instagram", "whatsapp"] as const) {
    for (const epoch of [undefined, 0, now - 25 * 3600]) {
      const text = captionFor({ ...dove, coupon_text: "Apply ₹50 coupon", price_verified_at_epoch: epoch }, channel);
      assert.doesNotMatch(text, /₹|% off|coupon/i);
      assert.match(text, /check today's price on Amazon/);
      assert.match(text, /^#ad /);
    }
    assert.match(captionFor({ ...dove, price_verified_at_epoch: now - 60 }, channel), /₹/);
  }
});

test("caption always discloses the affiliate link", () => {
  const text = captionFor(dove, "instagram");
  assert.match(text, /^#ad /);
  assert.match(text, /tag=dammaiprasad-21/);
  assert.match(text, /ascsubtag=bb-ig/);
});

test("postTelegram disables web page preview on sendMessage fallback", async () => {
  const { postTelegram } = await import("./social-post.ts");
  let sentBody: Record<string, unknown> | null = null;
  const fakeFetch = (async (_url: unknown, init?: RequestInit) => {
    sentBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  }) as typeof fetch;

  const noImgDeal: Deal = { ...dove, image_url: undefined };
  const res = await postTelegram(
    noImgDeal,
    { telegramToken: "tok", telegramChatId: "@chan" },
    fakeFetch,
  );
  assert.equal(res.ok, true);
  assert.equal(sentBody?.disable_web_page_preview, true);
});

test("vercel dashboard handler serves HTML and JSON endpoints", async () => {
  const { default: http } = await import("node:http");
  const { default: vercelHandler } = await import("../../api/index.mjs");
  const srv = http.createServer(vercelHandler);
  await new Promise<void>((resolve) => srv.listen(0, "127.0.0.1", () => resolve()));
  try {
    const addr = srv.address();
    assert.ok(addr && typeof addr === "object");
    const base = `http://127.0.0.1:${addr.port}`;

    const rootRes = await fetch(`${base}/`);
    assert.equal(rootRes.status, 200);
    assert.match(rootRes.headers.get("content-type") ?? "", /text\/html/);
    assert.match(await rootRes.text(), /DealDash Affiliate Bot/);

    const healthRes = await fetch(`${base}/healthz`);
    assert.equal(healthRes.status, 200);
    const healthJson = (await healthRes.json()) as { status?: string; ok?: boolean };
    assert.ok(healthJson.status || healthJson.ok);

    const notFoundRes = await fetch(`${base}/missing-route-check`);
    assert.equal(notFoundRes.status, 404);
  } finally {
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

