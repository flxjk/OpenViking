import { isAbsolute, resolve } from "node:path";
import { pathToFileURL } from "node:url";

/**
 * The OpenViking TypeScript SDK as this bundle's session transport.
 *
 * The session write path — health, ensure, append, commit — is the one that decides
 * what distillation ever sees, and it was the last piece of hand-rolled HTTP in this
 * bundle. It goes through the official SDK's typed client now, so the request shape,
 * the retry-visible errors and the `X-OpenViking-Actor-Peer` header come from the SDK
 * instead of from a second implementation that can drift from it.
 *
 * Reads that the plugin performs against raw paths it owns (profile injection, the
 * skill catalog, the pending-queue probes) keep using the shared HTTP layer: the SDK
 * exposes those as typed operations with different shapes, and rewriting them would be
 * a separate change with its own risks. `config.sdkTransport` selects the write path;
 * there is no silent half-switch.
 */

let loaded = null;

/**
 * Import the SDK, from an explicit path when one is configured.
 *
 * `sdkPath` (or `OPENVIKING_SDK_PATH`) is what a vendored checkout needs: the bundle
 * ships without the SDK as a dependency, so a local build is named rather than guessed.
 */
export async function loadOpenVikingSdk(config = {}, env = process.env) {
  const spec = String(config.sdkPath || env.OPENVIKING_SDK_PATH || "").trim();
  if (loaded && loaded.spec === spec) return loaded.module;
  let module = null;
  try {
    module = spec
      ? await import(pathToFileURL(isAbsolute(spec) ? spec : resolve(spec)).href)
      : await import("@openviking/sdk");
  } catch {
    module = null;
  }
  loaded = { spec, module };
  return module;
}

/** This bundle's callers read `{ ok, status, result, error }`; the SDK throws instead. */
function ok(result) {
  return { ok: true, status: 200, result };
}

function failed(error) {
  const status = Number(error?.statusCode);
  return {
    ok: false,
    status: Number.isFinite(status) ? status : 0,
    error: {
      code: String(error?.code ?? "UNKNOWN"),
      message: String(error?.message ?? "OpenViking request failed"),
    },
  };
}

async function envelope(work) {
  try {
    return ok(await work());
  } catch (error) {
    return failed(error);
  }
}

/** The capture payload is snake_case on the wire; the SDK's `Message` is camelCase. */
export function sdkMessage(payload = {}) {
  return {
    role: String(payload.role ?? "user"),
    ...(payload.content === undefined ? {} : { content: payload.content }),
    ...(Array.isArray(payload.parts) ? { parts: payload.parts } : {}),
    ...(payload.created_at ? { createdAt: String(payload.created_at) } : {}),
    ...(payload.peer_id ? { peerId: String(payload.peer_id) } : {}),
  };
}

/**
 * The five session calls `client.mjs` makes, or null when the SDK is not reachable.
 *
 * The actor peer is per call here and per client in the SDK, so one client is kept per
 * peer: a session that changes its peer must not inherit the previous one's header.
 */
export async function createSdkSessionTransport(config = {}, env = process.env) {
  const sdk = await loadOpenVikingSdk(config, env);
  if (typeof sdk?.OpenVikingClient !== "function") return null;
  const base = {
    baseUrl: config.baseUrl,
    // The shared header contract is `Authorization: Bearer`. The SDK's own `apiKey`
    // field would put the same key on the wire twice, so it stays unset.
    ...(config.apiKey ? { headers: { Authorization: `Bearer ${config.apiKey}` } } : {}),
    ...(config.account ? { account: config.account } : {}),
    ...(config.user ? { user: config.user } : {}),
    ...(config.requestTimeoutMs ? { timeout: config.requestTimeoutMs } : {}),
  };
  const clients = new Map();
  const clientFor = (actorPeerId = "") => {
    const peer = String(actorPeerId || "");
    if (!clients.has(peer)) {
      clients.set(peer, new sdk.OpenVikingClient({ ...base, ...(peer ? { actorPeerId: peer } : {}) }));
    }
    return clients.get(peer);
  };
  return {
    healthResult: () => envelope(() => clientFor().health()),
    ensureSessionResult: (sessionId, actorPeerId) => envelope(async () => {
      const client = clientFor(actorPeerId);
      // `sessionExists` first: the create call answers 409 for an existing session, and
      // an ensure is not an error there.
      if (await client.sessionExists(sessionId)) return { session_id: sessionId, existed: true };
      return client.createSession({ sessionId });
    }),
    getSession: async (sessionId, actorPeerId) => {
      const result = await envelope(() => clientFor(actorPeerId).getSession(sessionId, false));
      return result.ok ? result.result : null;
    },
    addMessage: (sessionId, payload, actorPeerId) => envelope(() =>
      clientFor(actorPeerId).addMessage(sessionId, sdkMessage(payload))),
    commitSession: (sessionId, actorPeerId) => envelope(() =>
      clientFor(actorPeerId).commitSession(sessionId, { keepRecentCount: 0 })),
  };
}
