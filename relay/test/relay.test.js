const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const { signPayload, dispatchWithRetry, createRelayServer } = require("../src/index");

test("signPayload produces valid sha256 HMAC signature", () => {
  const body = JSON.stringify({ event_id: "evt_1", amount: 500 });
  const secret = "test_secret";
  const expected = "sha256=" + crypto.createHmac("sha256", secret).update(body).digest("hex");
  assert.equal(signPayload(body, secret), expected);
});

test("dispatchWithRetry retries transient 503 failure and succeeds", async () => {
  let calls = 0;
  const mockFetch = async (_url, opts) => {
    calls += 1;
    assert.ok(opts.headers["X-Webhook-Signature"].startsWith("sha256="));
    if (calls === 1) return { ok: false, status: 503 };
    return { ok: true, status: 200 };
  };

  const result = await dispatchWithRetry(
    "http://api:8000/api/v1/webhooks/escrow",
    { event_id: "evt_retry_1", amount: 1200 },
    { baseDelayMs: 5, transport: mockFetch }
  );

  assert.equal(result.delivered, true);
  assert.equal(result.attempts, 2);
});

test("relay HTTP server responds healthy on /health", async () => {
  const server = createRelayServer();
  await new Promise((resolve) => server.listen(0, resolve));
  const { port } = server.address();

  try {
    const res = await fetch(`http://127.0.0.1:${port}/health`);
    assert.equal(res.status, 200);
    const json = await res.json();
    assert.equal(json.service, "nodejs-webhook-relay");
  } finally {
    server.close();
  }
});
