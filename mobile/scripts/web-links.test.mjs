import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

async function loadTs(path) {
  const source = await readFile(new URL(path, import.meta.url), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const module = { exports: {} };
  new Function("module", "exports", js)(module, module.exports);
  return module.exports;
}

const links = await loadTs("../src/utils/webLinks.ts");

test("each row opens the page from the account and main navigation", () => {
  const paths = Object.fromEntries(links.WEB_LINKS.map((link) => [link.key, link.path]));
  assert.deepEqual(paths, {
    setup: "/setup/overview",
    privacy: "/account/privacy",
    pdf_passwords: "/account/pdf-passwords",
    tribes: "/account/tribes",
    separator_sheets: "/account/separator-sheets",
  });
});

test("the URL is server address plus path, nothing else", () => {
  assert.equal(links.webUrl("https://docuelevate.example.com/", "/account/tribes"), "https://docuelevate.example.com/account/tribes");
  assert.equal(links.webUrl("http://localhost:8000", "/setup/overview"), "http://localhost:8000/setup/overview");
});

test("no token or query ever ends up in an opened URL", () => {
  for (const link of links.WEB_LINKS) {
    const url = links.webUrl("https://docuelevate.example.com", link.path);
    assert.ok(url && !/[?#@]|token|de_/i.test(url.replace("https://docuelevate.example.com", "")));
  }
  assert.equal(links.webUrl("https://x.example.com", "/a?token=de_secret"), null);
  assert.equal(links.webUrl("https://x.example.com", "/a#frag"), null);
});

test("anything that is not an http(s) server address is refused", () => {
  assert.equal(links.webUrl("", "/account/tribes"), null);
  assert.equal(links.webUrl("javascript:alert(1)", "/account/tribes"), null);
  assert.equal(links.webUrl("https://x.example.com?token=abc", "/account/tribes"), null);
  assert.equal(links.webUrl("https://x.example.com", "account/teams"), null);
});
