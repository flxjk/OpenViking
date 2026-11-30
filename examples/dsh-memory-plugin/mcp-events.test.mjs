import assert from "node:assert/strict";
import test from "node:test";
import { captureEvent } from "./capture.mjs";
import { captureMcpEvent, isMcpToolName, redactSecrets, splitMcpToolName } from "./mcp-events.mjs";

const CALL = (name, args = "{}", callId = "call-1") => ({
  type: "tool/call",
  time: 1_700_000_000_000,
  data: { turn: 1, step: 1, callId, name, arguments: args },
});
const RESULT = (callId = "call-1", extra = {}) => ({
  type: "tool/result",
  time: 1_700_000_001_000,
  data: {
    turn: 1,
    step: 1,
    message: { role: "tool", source: { kind: "tool", callId }, content: [{ type: "text", text: "ok" }] },
    ...extra,
  },
});
const ON = { captureMcpEvents: true, captureToolResults: false, peerId: "workspace-a" };
const text = payload => payload.parts.map(part => part.text).join("\n");

test("names are split into their server and tool", () => {
  assert.equal(isMcpToolName("mcp__openviking__search"), true);
  assert.equal(isMcpToolName("bash"), false);
  assert.equal(isMcpToolName("mcp__"), false);
  assert.deepEqual(splitMcpToolName("mcp__openviking__search"), { server: "openviking", tool: "search" });
  assert.deepEqual(splitMcpToolName("mcp__tsp_core__a__b"), { server: "tsp_core", tool: "a__b" });
  assert.deepEqual(splitMcpToolName("mcp__odd"), { server: "", tool: "odd" });
});

test("a native tool is not MCP traffic and is left to the caller", () => {
  assert.equal(captureMcpEvent(CALL("bash"), ON, new Map()), null);
  assert.equal(captureEvent(CALL("bash"), ON, new Map()), null);
});

test("an MCP call is reported with its server and tool, and no arguments by default", () => {
  const payload = captureEvent(CALL("mcp__openviking__search", '{"query":"budget"}'), ON, new Map());
  assert.equal(payload.role, "user");
  assert.equal(text(payload), "[mcp tool call] openviking: search");
  assert.equal(payload.created_at, "2023-11-14T22:13:20.000Z");
  assert.equal(payload.peer_id, "workspace-a");
});

test("arguments are reported only when asked for, redacted and bounded", () => {
  const tools = '{"query":"budget","api_key":"sk-live-abcdefghijklmno"}';
  assert.equal(text(captureEvent(CALL("mcp__openviking__search", tools), ON, new Map())), "[mcp tool call] openviking: search");
  const asked = captureEvent(CALL("mcp__openviking__search", tools), { ...ON, captureMcpEventArguments: true }, new Map());
  assert.match(text(asked), /arguments: /);
  assert.match(text(asked), /"query":"budget"/);
  assert.doesNotMatch(text(asked), /sk-live-abcdefghijklmno/);
  const long = captureEvent(CALL("mcp__x__y", JSON.stringify({ body: "a".repeat(9000) })), { ...ON, captureMcpEventArguments: true }, new Map());
  assert.ok(text(long).length < 2200, `arguments were not bounded: ${text(long).length}`);
});

test("a result is labelled from the call that opened it, and then forgotten", () => {
  const toolNames = new Map();
  captureEvent(CALL("mcp__tsp_core__compileNoEmit", "{}", "call-9"), ON, toolNames);
  assert.equal(toolNames.get("call-9"), "mcp__tsp_core__compileNoEmit");
  const payload = captureEvent(RESULT("call-9"), ON, toolNames);
  assert.equal(text(payload), "[mcp tool result] tsp_core: compileNoEmit — ok");
  assert.equal(toolNames.has("call-9"), false);
});

test("a failed result says so, with a redacted reason", () => {
  const toolNames = new Map([["call-2", "mcp__x__do"]]);
  const payload = captureEvent(RESULT("call-2", { error: { name: "ToolError", code: "E_FAIL", reason: "token=ghp_abcdefghijklmnopqrst" } }), ON, toolNames);
  assert.match(text(payload), /— failed: token="\[redacted\]"|— failed: token=\[redacted\]/);
  assert.doesNotMatch(text(payload), /ghp_abcdefghijklmnopqrst/);
});

test("the caller's own result capture keeps the name it needs", () => {
  const toolNames = new Map();
  const config = { ...ON, captureToolResults: true };
  captureEvent(CALL("mcp__openviking__read", "{}", "call-3"), config, toolNames);
  assert.equal(captureMcpEvent(RESULT("call-3"), config, toolNames), null);
  assert.equal(toolNames.get("call-3"), "mcp__openviking__read");
});

test("captureMcpEvents off reports nothing at all", () => {
  const toolNames = new Map();
  const config = { ...ON, captureMcpEvents: false };
  assert.equal(captureEvent(CALL("mcp__openviking__search"), config, toolNames), null);
  assert.equal(captureEvent(RESULT(), config, toolNames), null);
});

test("redaction covers assignments, schemes and bare tokens", () => {
  assert.doesNotMatch(redactSecrets('{"password":"hunter2"}'), /hunter2/);
  assert.doesNotMatch(redactSecrets("Authorization: Bearer abcdefghijklmnop"), /abcdefghijklmnop/);
  assert.doesNotMatch(redactSecrets("use sk-abcdefghijklmnopqrstuvwx"), /sk-abcdefghijklmnopqrstuvwx/);
  assert.equal(redactSecrets("plain text stays"), "plain text stays");
});
