// Exercise a real Pi tool execution across admission waits on both agent turns.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { pathToFileURL } from "node:url";
import {
  PI_CODING_AGENT_ROOT, createFakeProxy, createTestModelRuntime, eligible503, loadPiAi, sse200,
} from "./native-replay.mjs";
import { createQueueWaitStream } from "./queue-wait.mjs";

test("native agent: waiting on both sides of a tool call executes it exactly once", { timeout: 30000 }, async () => {
  const require = createRequire(path.join(PI_CODING_AGENT_ROOT, "package.json"));
  const manifest = require.resolve("@earendil-works/pi-agent-core/package.json");
  const entry = JSON.parse(readFileSync(manifest, "utf8")).main;
  const { agentLoop } = await import(pathToFileURL(path.resolve(path.dirname(manifest), entry)).href);
  const pi = await loadPiAi();
  const { runtime, cleanup } = await createTestModelRuntime();
  const call = { index: 0, id: "call_probe", type: "function", function: { name: "probe", arguments: '{"value":"one"}' } };
  const frame = JSON.stringify({ choices: [{ index: 0, delta: { role: "assistant", tool_calls: [call] }, finish_reason: "tool_calls" }] });
  const proxy = createFakeProxy([
    eligible503(), { ...sse200(), body: `data: ${frame}\n\ndata: [DONE]\n\n` }, eligible503(), sse200(),
  ]);
  try {
    const base = await proxy.baseUrl();
    const waits = [];
    runtime.registerProvider("zai", {
      api: "openai-completions",
      streamSimple: createQueueWaitStream({
        streamSimple: pi.streamSimple, createEventStream: pi.createEventStream,
        allowedBaseUrls: [base], sleep: async ms => { waits.push(ms); },
      }),
    });
    const executions = [];
    const tool = {
      name: "probe", label: "Probe", description: "Record one synthetic action",
      parameters: { type: "object", properties: { value: { type: "string" } }, required: ["value"] },
      execute: async (id, args) => {
        executions.push({ id, args });
        return { content: [{ type: "text", text: "recorded" }], details: {} };
      },
    };
    const model = { ...runtime.getModel("zai", "glm-5.3-flash"), baseUrl: base };
    const options = {
      model, apiKey: "synthetic-loopback-key", maxRetries: 0, convertToLlm: messages => messages,
      fetch(input, init) {
        assert.equal(new URL(input instanceof Request ? input.url : String(input)).origin, new URL(base).origin);
        return globalThis.fetch(input, init);
      },
    };
    const events = [];
    const stream = agentLoop(
      [{ role: "user", content: "Use the probe", timestamp: 1 }], { messages: [], tools: [tool] },
      options, undefined, runtime.streamSimple.bind(runtime),
    );
    for await (const event of stream) events.push(event);
    assert.deepEqual(executions, [{ id: call.id, args: { value: "one" } }]);
    assert.equal(events.filter(event => event.type === "tool_execution_end").length, 1);
    assert.equal(events.at(-1).type, "agent_end");
    assert.equal(events.at(-1).messages.at(-1).stopReason, "stop");
    assert.equal(waits.length, 2);
    assert.equal(proxy.requests.length, 4);
    const bodies = proxy.requests.map(request => JSON.parse(request.body));
    assert.deepEqual(bodies[0], bodies[1]);
    assert.deepEqual(bodies[2], bodies[3]);
    assert.deepEqual(bodies[0].tools.map(tool => tool.function.name), ["probe"]);
    const calls = bodies[3].messages.flatMap(message => message.tool_calls ?? []);
    assert.deepEqual(calls.map(tool => tool.id), [call.id]);
    const results = bodies[3].messages.filter(message => message.role === "tool");
    assert.deepEqual(results.map(message => [message.tool_call_id, message.content]), [[call.id, "recorded"]]);
  } finally {
    cleanup();
    await proxy.close();
  }
});
