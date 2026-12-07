import assert from "node:assert/strict"
import { test } from "node:test"
import path from "node:path"
import { finalAssistantText, readProofRoundTrip } from "../free-router/cloud-test.mjs"

const proof = "PORTABLE_CLOUD_0123456789abcdef0123456789abcdef"
const root = path.resolve("/tmp/portable-cloud-test")
const call = { role: "assistant", tool_calls: [{ id: "call-1", type: "function", function: {
  name: "read", arguments: JSON.stringify({ path: "./portable-cloud-proof.txt" }) } }] }
const result = { role: "tool", tool_call_id: "call-1", content: `1: ${proof}` }

test("cloud check requires the real read call, matching tool result, and exact synthetic file", () => {
  assert.equal(readProofRoundTrip({ messages: [call, result] }, proof, root), true)
  assert.equal(readProofRoundTrip({ messages: [call, { ...result, tool_call_id: "other" }] }, proof, root), false)
  const outside = { ...call, tool_calls: [{ ...call.tool_calls[0], function: {
    ...call.tool_calls[0].function, arguments: JSON.stringify({ path: "../portable-cloud-proof.txt" }) } }] }
  assert.equal(readProofRoundTrip({ messages: [outside, result] }, proof, root), false)
  assert.equal(readProofRoundTrip({ messages: [call, { ...result, content: "no proof" }] }, proof, root), false)
})

test("cloud check judges the final assistant text, never the prompt or tool-output nonce", () => {
  const output = [
    { type: "tool_use", part: { type: "tool", state: { output: proof } } },
    { type: "text", part: { type: "text", text: "I could not read the file." } },
  ].map(JSON.stringify).join("\n")
  assert.equal(finalAssistantText(output), "I could not read the file.")
  const valid = JSON.stringify({ type: "text", part: { type: "text", text: `Result: ${proof}` } })
  assert.equal(finalAssistantText(valid).includes(proof), true)
  assert.equal(finalAssistantText("diagnostic " + proof), "")
})
