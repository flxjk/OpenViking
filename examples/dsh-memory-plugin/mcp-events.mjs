import { truncateCaptureText } from "./shared/capture-utils.mjs";

/**
 * MCP tool traffic as memory.
 *
 * DSH records every external tool call as session events: `tool/call` carries
 * `{ turn, step, callId, name, arguments }`, and `tool/result` carries the result
 * message plus an optional error. Before this module a call only left a name in a
 * lookup table, so extraction saw the conversation and never what the conversation
 * did — a turn spent on twenty MCP calls distilled as if nothing had happened.
 *
 * Only MCP traffic is reported (`mcp__<server>__<tool>`), and only the call and its
 * outcome unless the person asks for the arguments. Arguments are the part that
 * carries credentials, so when they are asked for they are redacted and bounded
 * before they leave the process.
 *
 * Roles: OpenViking messages are user- or assistant-shaped, and the DSH capture path
 * already files tool results on the user side, so this module does the same rather
 * than inventing a third role the extraction model has never been trained on.
 */
export const MCP_TOOL_PREFIX = "mcp__";

const ARGUMENT_MAX_CHARS = 2000;
const REASON_MAX_CHARS = 200;

const SECRET_ASSIGNMENT = /("?(?:api[_-]?key|apikey|authorization|auth|bearer|password|passwd|secret|token|access[_-]?token|refresh[_-]?token|private[_-]?key|client[_-]?secret|credential)s?"?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;}]+)/gi;
const SECRET_SCHEME = /\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}/g;
const SECRET_TOKEN = /\b(?:sk|pk|ghp|gho|ghs|github_pat|xox[abprs])[-_][A-Za-z0-9_-]{12,}\b/g;

export function isMcpToolName(name) {
  return typeof name === "string" && name.startsWith(MCP_TOOL_PREFIX) && name.length > MCP_TOOL_PREFIX.length;
}

/** `mcp__<server>__<tool>` split back apart; a name that does not fit that shape stays whole. */
export function splitMcpToolName(name) {
  const rest = String(name ?? "").slice(MCP_TOOL_PREFIX.length);
  const at = rest.indexOf("__");
  return at > 0
    ? { server: rest.slice(0, at), tool: rest.slice(at + 2) }
    : { server: "", tool: rest };
}

/**
 * Credentials are the one thing tool arguments must not carry into memory.
 *
 * The scheme rule runs first: `Authorization: Bearer <token>` would otherwise see the
 * assignment rule consume the bare word `Bearer` and leave the token itself in place.
 */
export function redactSecrets(text) {
  return String(text ?? "")
    .replace(SECRET_SCHEME, "[redacted]")
    .replace(SECRET_TOKEN, "[redacted]")
    .replace(SECRET_ASSIGNMENT, '$1"[redacted]"');
}

function eventTime(event) {
  const time = Number(event?.time);
  if (!Number.isFinite(time) || time < 0) return "";
  try {
    return new Date(time).toISOString();
  } catch {
    return "";
  }
}

function callText(server, tool, args, config) {
  const head = `[mcp tool call] ${server ? `${server}: ` : ""}${tool}`;
  if (config.captureMcpEventArguments !== true) return head;
  const raw = typeof args === "string" ? args : args === undefined || args === null ? "" : JSON.stringify(args);
  const bounded = truncateCaptureText(redactSecrets(raw), ARGUMENT_MAX_CHARS);
  return bounded ? `${head}\narguments: ${bounded}` : head;
}

function resultText(server, tool, event) {
  const failed = Boolean(event?.data?.error) || event?.data?.message?.isError === true;
  const reason = typeof event?.data?.error?.reason === "string"
    ? truncateCaptureText(redactSecrets(event.data.error.reason), REASON_MAX_CHARS)
    : "";
  return `[mcp tool result] ${server ? `${server}: ` : ""}${tool} — ${failed ? "failed" : "ok"}${reason ? `: ${reason}` : ""}`;
}

function payload(text, event, config) {
  const body = { role: "user", parts: [{ type: "text", text }] };
  const at = eventTime(event);
  if (at) body.created_at = at;
  if (config.peerId) body.peer_id = config.peerId;
  return body;
}

/**
 * The MCP half of `captureEvent`, or null when this event is not MCP traffic that this
 * module reports.
 *
 * It owns `toolNames` for the calls it reports, so a result can be labelled with the
 * tool that produced it. A result is reported here only while `captureToolResults` is
 * off: with it on, the caller's own result path captures the message in full, and this
 * module leaves the name in place for it and stays out of the way.
 */
export function captureMcpEvent(event, config = {}, toolNames = new Map()) {
  if (config.captureMcpEvents === false) return null;
  if (event?.type === "tool/call") {
    const name = String(event.data?.name ?? "");
    if (!isMcpToolName(name)) return null;
    toolNames.set(String(event.data?.callId ?? ""), name);
    const { server, tool } = splitMcpToolName(name);
    return payload(callText(server, tool, event.data?.arguments, config), event, config);
  }
  if (event?.type !== "tool/result") return null;
  const callId = String(event.data?.message?.source?.callId || event.data?.message?.content?.[0]?.toolCallId || "");
  const name = toolNames.get(callId) ?? "";
  if (!isMcpToolName(name)) return null;
  if (config.captureToolResults === true) return null;
  toolNames.delete(callId);
  const { server, tool } = splitMcpToolName(name);
  return payload(resultText(server, tool, event), event, config);
}
