import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

/** Transpile a TypeScript source file and run it with the given fake modules. */
async function loadTs(path, modules) {
  const source = await readFile(new URL(path, import.meta.url), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const module = { exports: {} };
  const fakeRequire = (name) => {
    if (name in modules) return modules[name];
    throw new Error(`unexpected import ${name}`);
  };
  new Function("module", "exports", "require", js)(module, module.exports, fakeRequire);
  return module.exports;
}

const apiError = await loadTs("../src/services/apiError.ts", {});
const errors = await loadTs("../src/utils/errors.ts", {
  "../i18n": { t: (key) => key },
  "../services/apiError": apiError,
});
const { ApiError } = apiError;

test("timeouts and aborts get their own message instead of the generic fallback", () => {
  assert.equal(errors.userMessage(new TypeError("Network request timed out"), "upload.failed"), "errors.timeout");
  const abort = new Error("Aborted");
  abort.name = "AbortError";
  assert.equal(errors.userMessage(abort, "upload.failed"), "errors.network");
  assert.equal(errors.userMessage(new TypeError("Network request failed"), "upload.failed"), "errors.network");
});

test("HTTP status codes map to readable messages", () => {
  assert.equal(errors.userMessage(new ApiError("HTTP 413", 413), "upload.failed"), "errors.too_large");
  assert.equal(errors.userMessage(new ApiError("HTTP 502", 502), "upload.failed"), "errors.server");
  assert.equal(errors.userMessage(new ApiError("HTTP 401", 401), "upload.failed"), "errors.session_expired");
  assert.equal(errors.userMessage(new ApiError("File type not allowed", 400), "upload.failed"), "File type not allowed");
  assert.equal(errors.userMessage(new ApiError("HTTP 403", 403), "upload.failed"), "upload.failed");
  assert.equal(errors.userMessage(new SyntaxError("JSON Parse error"), "upload.failed"), "upload.failed");
});

test("errorDetail gives a short technical reason for screenshots", () => {
  assert.equal(errors.errorDetail(new ApiError("HTTP 403", 403)), "HTTP 403");
  assert.equal(errors.errorDetail(new SyntaxError("JSON Parse error")), "SyntaxError: JSON Parse error");
  assert.equal(errors.errorDetail("x".repeat(500)).length, 160);
  assert.equal(errors.errorDetail(null), undefined);
});
