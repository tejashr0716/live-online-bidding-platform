const http = require("node:http");
const crypto = require("node:crypto");

const PORT = Number(process.env.RELAY_PORT || 8090);
const WEBHOOK_SECRET = process.env.WEBHOOK_SECRET || "whsec_dev_auction_escrow_2026";

/**
 * Computes an HMAC-SHA256 signature header compatible with FastAPI's verifier.
 */
function signPayload(rawBody, secret = WEBHOOK_SECRET) {
  const digest = crypto.createHmac("sha256", secret).update(rawBody).digest("hex");
  return `sha256=${digest}`;
}

/**
 * Dispatches an outbound webhook event with exponential backoff retries.
 */
async function dispatchWithRetry(targetUrl, eventPayload, {
  secret = WEBHOOK_SECRET,
  maxRetries = 3,
  baseDelayMs = 50,
  transport = fetch,
} = {}) {
  const rawBody = JSON.stringify(eventPayload);
  const signature = signPayload(rawBody, secret);

  let lastError = null;
  for (let attempt = 1; attempt <= maxRetries; attempt++) {
    try {
      const response = await transport(targetUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Webhook-Signature": signature,
          "X-Idempotency-Key": eventPayload.event_id,
        },
        body: rawBody,
      });

      if (response.ok) {
        return { delivered: true, attempts: attempt, status: response.status, signature };
      }
      lastError = new Error(`Webhook target returned HTTP ${response.status}`);
    } catch (err) {
      lastError = err;
    }

    if (attempt < maxRetries) {
      await new Promise((resolve) => setTimeout(resolve, baseDelayMs * (2 ** (attempt - 1))));
    }
  }

  return { delivered: false, attempts: maxRetries, error: lastError ? lastError.message : "Failed" };
}

/**
 * Creates the Node.js HTTP server for health checks and manual/triggered dispatch.
 */
function createRelayServer({ dispatchFn = dispatchWithRetry } = {}) {
  return http.createServer(async (req, res) => {
    if (req.method === "GET" && req.url === "/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "healthy", service: "nodejs-webhook-relay" }));
      return;
    }

    if (req.method === "POST" && req.url === "/dispatch") {
      let body = "";
      req.on("data", (chunk) => { body += chunk; });
      req.on("end", async () => {
        try {
          const parsed = JSON.parse(body || "{}");
          if (!parsed.target_url || !parsed.event) {
            res.writeHead(400, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ error: "target_url and event are required" }));
            return;
          }
          const result = await dispatchFn(parsed.target_url, parsed.event);
          res.writeHead(result.delivered ? 200 : 502, { "Content-Type": "application/json" });
          res.end(JSON.stringify(result));
        } catch (err) {
          res.writeHead(400, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: err.message }));
        }
      });
      return;
    }

    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "Not found" }));
  });
}

if (require.main === module) {
  const server = createRelayServer();
  server.listen(PORT, () => {
    console.log(`Node.js Webhook Relay listening on port ${PORT}`);
  });
}

module.exports = { signPayload, dispatchWithRetry, createRelayServer };
