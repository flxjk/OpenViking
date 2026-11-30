import assert from "node:assert/strict";
import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { createSdkSessionTransport, loadOpenVikingSdk, sdkMessage } from "./ov-sdk.mjs";

const STUB = `
export class OpenVikingError extends Error {}
export class OpenVikingClient {
  constructor(config) {
    this.config = config;
    globalThis.__configs = globalThis.__configs || [];
    globalThis.__configs.push(config);
  }
  async health() { return true; }
  async sessionExists(id) {
    if (id === "boom") {
      const error = new Error("server unavailable");
      error.statusCode = 503;
      error.code = "UNAVAILABLE";
      throw error;
    }
    return id === "known";
  }
  async createSession(options) { return { session_id: options.sessionId, created: true }; }
  async getSession(id) {
    if (id === "missing") {
      const error = new Error("no such session");
      error.statusCode = 404;
      error.code = "NOT_FOUND";
      throw error;
    }
    return { session_id: id };
  }
  async addMessage(id, message) { return { id, message }; }
  async commitSession(id, options) { return { id, options }; }
}
`;

let dir = "";

test.before(async () => {
  dir = await mkdtemp(join(tmpdir(), "ov-sdk-"));
  await writeFile(join(dir, "index.mjs"), STUB);
});

test("the capture payload is translated into the SDK's message shape", () => {
  assert.deepEqual(sdkMessage({ role: "user", parts: [{ type: "text", text: "hi" }], created_at: "t", peer_id: "p" }), {
    role: "user",
    parts: [{ type: "text", text: "hi" }],
    createdAt: "t",
    peerId: "p",
  });
  assert.deepEqual(sdkMessage({ content: "plain" }), { role: "user", content: "plain" });
});

test("a path that holds no SDK is a null, not a throw", async () => {
  assert.equal(await loadOpenVikingSdk({ sdkPath: join(dir, "absent.mjs") }, {}), null);
  assert.equal(await loadOpenVikingSdk({}, { OPENVIKING_SDK_PATH: "" }), null);
  assert.equal(await createSdkSessionTransport({ sdkPath: join(dir, "absent.mjs") }, {}), null);
});

test("the session write path goes through the SDK and keeps this bundle's envelope", async () => {
  globalThis.__configs = [];
  const transport = await createSdkSessionTransport({
    sdkPath: join(dir, "index.mjs"),
    baseUrl: "http://127.0.0.1:1933",
    apiKey: "k",
    account: "default",
    user: "default",
    requestTimeoutMs: 5000,
  }, {});
  assert.notEqual(transport, null);

  assert.deepEqual(await transport.healthResult(), { ok: true, status: 200, result: true });

  // An existing session is an ensure, not the 409 the create call would answer.
  assert.deepEqual(await transport.ensureSessionResult("known", "peer-a"), {
    ok: true,
    status: 200,
    result: { session_id: "known", existed: true },
  });
  assert.deepEqual(await transport.ensureSessionResult("fresh", "peer-a"), {
    ok: true,
    status: 200,
    result: { session_id: "fresh", created: true },
  });

  assert.equal(await transport.getSession("missing", "peer-a"), null);
  const failed = await transport.addMessage("missing", {}, "peer-a");
  assert.equal(failed.ok, true);

  const appended = await transport.addMessage("known", { role: "user", parts: [], created_at: "t" }, "peer-a");
  assert.deepEqual(appended.result.message, { role: "user", parts: [], createdAt: "t" });

  const committed = await transport.commitSession("known", "peer-a");
  assert.deepEqual(committed.result.options, { keepRecentCount: 0 });
});

test("a server error keeps its status and code, so the caller can retry on them", async () => {
  const transport = await createSdkSessionTransport({ sdkPath: join(dir, "index.mjs"), baseUrl: "http://x" }, {});
  assert.deepEqual(await transport.ensureSessionResult("boom", ""), {
    ok: false,
    status: 503,
    error: { code: "UNAVAILABLE", message: "server unavailable" },
  });
  // A read that fails is still `null`, which is what the recall path expects of it.
  assert.equal(await transport.getSession("missing", ""), null);
});

test("one client per actor peer, so a session never inherits another peer's header", async () => {
  globalThis.__configs = [];
  const transport = await createSdkSessionTransport({ sdkPath: join(dir, "index.mjs"), baseUrl: "http://x" }, {});
  await transport.healthResult();
  await transport.ensureSessionResult("a", "peer-a");
  await transport.ensureSessionResult("b", "peer-b");
  await transport.ensureSessionResult("c", "peer-b");
  const peers = globalThis.__configs.map(config => config.actorPeerId ?? "");
  assert.deepEqual(peers, ["", "peer-a", "peer-b"]);
  assert.equal(globalThis.__configs[0].headers, undefined);
});

test("the credential stays on the shared bearer contract, never doubled", async () => {
  globalThis.__configs = [];
  const transport = await createSdkSessionTransport({ sdkPath: join(dir, "index.mjs"), baseUrl: "http://x", apiKey: "k" }, {});
  await transport.healthResult();
  assert.deepEqual(globalThis.__configs[0].headers, { Authorization: "Bearer k" });
  assert.equal(globalThis.__configs[0].apiKey, undefined);
});
