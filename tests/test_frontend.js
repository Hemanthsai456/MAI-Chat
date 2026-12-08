"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

// Ensure Node has no browser window object when loading static/logic.js
assert.equal(typeof globalThis.window, "undefined");

const logic = require(path.join(__dirname, "..", "static", "logic.js"));

test("loads cleanly without window and exposes MAIChatLogic on globalThis", () => {
  assert.ok(logic);
  assert.equal(globalThis.MAIChatLogic, logic);
});

test("parseCitationSegments handles adjacent, out-of-range, and script-like text", () => {
  const segs = logic.parseCitationSegments(
    '<script>alert(1)</script> Pro is $29[1][2] and bogus [99].',
    [1, 2]
  );
  assert.deepEqual(segs, [
    { type: "text", text: "<script>alert(1)</script> Pro is $29" },
    { type: "cite", id: 1, raw: "[1]" },
    { type: "cite", id: 2, raw: "[2]" },
    { type: "text", text: " and bogus [99]." },
  ]);

  assert.deepEqual(logic.parseCitationSegments("", [1]), []);
  assert.deepEqual(logic.parseCitationSegments("No markers", null), [
    { type: "text", text: "No markers" },
  ]);
});

test("safeHttpUrl rejects javascript:, data:, file: and allows http/https only", () => {
  assert.equal(logic.safeHttpUrl("https://example.com/docs?q=1"), "https://example.com/docs?q=1");
  assert.equal(logic.safeHttpUrl("http://example.com"), "http://example.com/");
  assert.equal(logic.safeHttpUrl("javascript:alert(1)"), null);
  assert.equal(logic.safeHttpUrl("data:text/html,<script>alert(1)</script>"), null);
  assert.equal(logic.safeHttpUrl("file:///etc/passwd"), null);
  assert.equal(logic.safeHttpUrl(""), null);
  assert.equal(logic.safeHttpUrl(null), null);
});

test("makeSourceAnchorId produces unique safe IDs from taskId and source number only", () => {
  const id1 = logic.makeSourceAnchorId("abc123/../../evil<script>", 1);
  const id2 = logic.makeSourceAnchorId("abc123/../../evil<script>", 2);
  assert.match(id1, /^src-[a-zA-Z0-9_-]+-1$/);
  assert.match(id2, /^src-[a-zA-Z0-9_-]+-2$/);
  assert.notEqual(id1, id2);
});

test("getAnswerModeBadge returns approved wording for llm, extractive, and not_found", () => {
  assert.equal(logic.getAnswerModeBadge("llm"), "AI answer");
  assert.equal(logic.getAnswerModeBadge("extractive"), "Taken from the pages");
  assert.equal(logic.getAnswerModeBadge("not_found"), "Not found in the crawled pages");
});

test("buildScopeSummaryModel handles empty arrays, hosts, skipped reasons, partial, and js_suspected", () => {
  const emptyModel = logic.buildScopeSummaryModel(null, { pages: [] });
  assert.equal(emptyModel.pagesFetched, 0);
  assert.deepEqual(emptyModel.hosts, []);
  assert.deepEqual(emptyModel.skipped, []);
  assert.equal(emptyModel.partial, false);
  assert.equal(emptyModel.jsSuspected, 0);

  const fullModel = logic.buildScopeSummaryModel(
    {
      pages_fetched: 5,
      primary_host: "example.com",
      external_hosts: ["partner.org"],
      skipped: { robots: 2, scope: 3, cap: 1, duplicate: 4, type: 1, error: 0 },
      partial: true,
      partial_reason: "timeout (120s)",
      js_suspected: 2,
    },
    {}
  );
  assert.equal(fullModel.pagesFetched, 5);
  assert.equal(fullModel.hosts.length, 2);
  assert.equal(fullModel.hosts[0].origin, "primary");
  assert.equal(fullModel.hosts[1].origin, "external");
  assert.deepEqual(fullModel.skipped, [
    { reason: "robots", count: 2 },
    { reason: "scope", count: 3 },
    { reason: "cap", count: 1 },
    { reason: "duplicate", count: 4 },
    { reason: "type", count: 1 },
  ]);
  assert.equal(fullModel.partial, true);
  assert.equal(fullModel.partialReason, "timeout (120s)");
  assert.equal(fullModel.jsSuspected, 2);
});

test("wake retry backoff schedule covers ~74s across 7 retries and stops cleanly", () => {
  assert.deepEqual(logic.WAKE_RETRY_DELAYS_MS, [2000, 4000, 8000, 15000, 15000, 15000, 15000]);
  const totalMs = logic.WAKE_RETRY_DELAYS_MS.reduce((a, b) => a + b, 0);
  assert.equal(totalMs, 74000);
  assert.equal(logic.getWakeRetryDelayMs(0), 2000);
  assert.equal(logic.getWakeRetryDelayMs(6), 15000);
  assert.equal(logic.getWakeRetryDelayMs(7), null);
  assert.equal(logic.getWakeRetryDelayMs(-1), null);
});

test("formatErrorHint formats 404, 429 with Retry-After, and 503 waking-up messages", () => {
  assert.match(logic.formatErrorHint(404, {}, null), /Session expired/i);
  assert.equal(
    logic.formatErrorHint(429, { error: "Rate limit exceeded." }, "12"),
    "Rate limit exceeded. Please retry in 12s."
  );
  assert.equal(
    logic.formatErrorHint(429, { error: "Too many requests." }, null),
    "Too many requests. Please wait a moment before trying again."
  );
  assert.match(logic.formatErrorHint(503, {}, null), /Waking up the server/i);
});
