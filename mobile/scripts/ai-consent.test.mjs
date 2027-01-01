import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../src/utils/aiConsent.ts", import.meta.url), "utf8");
const module = { exports: {} };
new Function(
  "module",
  "exports",
  ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } })
    .outputText
)(module, module.exports);
const { aiServices, consentOpen } = module.exports;

test("the server decides whether the question is open", () => {
  assert.equal(consentOpen({ ai_consent_open: true }), true);
  // A Tribe without AI: on by default for the account, but nobody is asked.
  assert.equal(
    consentOpen({ ai_consent_open: false, ai_processing_enabled: true, ai_processing_choice: null }),
    false
  );
});

test("an older server is asked about the account's own answer", () => {
  assert.equal(consentOpen({ ai_processing_enabled: true, ai_processing_choice: null }), true);
  assert.equal(consentOpen({ ai_processing_enabled: true, ai_processing_choice: true }), false);
  assert.equal(consentOpen({ ai_processing_enabled: false, ai_processing_choice: null }), false);
  assert.equal(consentOpen({}), false);
});

test("every outside AI service is named once, other services are not", () => {
  const rows = [
    { key: "ai_gateway", name: "AI gateway (internal)", ai: true },
    { key: "openai", name: "OpenAI", ai: true },
    { key: "extra", name: "OpenAI", ai: true },
    { key: "extra", name: "Anthropic", ai: true },
    { key: "sentry", name: "Sentry", ai: false },
  ];
  assert.deepEqual(aiServices(rows), ["OpenAI", "Anthropic"]);
  assert.deepEqual(aiServices(rows.slice(0, 1)), ["AI gateway (internal)"]);
  assert.deepEqual(aiServices([rows[4]]), []);
});
