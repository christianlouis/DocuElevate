import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

async function load(path, modules = {}) {
  const source = await readFile(new URL(path, import.meta.url), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  }).outputText;
  const module = { exports: {} };
  new Function("module", "exports", "require", js)(module, module.exports, (name) => modules[name] ?? {});
  return module.exports;
}

const brand = await load("../src/utils/brand.ts");
const apiError = await load("../src/services/apiError.ts");
const { mapLook, NO_LOOK, LookStore, LOOK_KEY, rename } = brand;

const LOGO = `/branding/${"a".repeat(32)}`;
const SHADES = ["accent", "soft", "tint", "ink", "muted", "line", "edge", "sky", "sky_text"];
const COLORS = Object.fromEntries(SHADES.map((name, index) => [name, `#${String(index).repeat(6)}`]));
const ACME = { name: "Acme Archive", logo_url: LOGO, colors: COLORS };

test("reads the look, and keeps what is built in for everything missing or odd", () => {
  const look = mapLook(ACME);
  assert.equal(look.name, "Acme Archive");
  assert.equal(look.logo, LOGO);
  assert.equal(look.colors.accent, COLORS.accent);
  assert.equal(look.colors.next.blue, COLORS.accent);
  assert.equal(look.colors.next.danger, NO_LOOK.colors.next.danger);
  for (const odd of [null, {}, { name: null, logo_url: null, colors: null }, { name: " ", logo_url: 5, colors: "x" }]) {
    assert.deepEqual(mapLook(odd), NO_LOOK);
  }
  assert.equal(mapLook({ logo_url: "https://elsewhere.example/x.png" }).logo, null);
  assert.equal(mapLook({ colors: { ...COLORS, sky: "red" } }).colors, NO_LOOK.colors);
});

test("only the name in texts changes", () => {
  assert.equal(rename("Open DocuElevate.", "Acme $& Co"), "Open Acme $& Co.");
  assert.equal(rename("Open DocuElevate.", null), "Open DocuElevate.");
  assert.equal(rename("https://x/DocuElevate X-DocuElevate-Tribe", "Acme"), "https://x/DocuElevate X-DocuElevate-Tribe");
});

test("texts of the app use the name, names of documents stay", async () => {
  const state = [];
  const react = { useState: (value) => [value, (next) => state.push(next)], useCallback: (f) => f, useMemo: (f) => f() };
  Object.assign(react, { useEffect: () => {}, createContext: () => ({}), createElement: (_type, props) => props });
  const en = JSON.parse(await readFile(new URL("../src/i18n/en.json", import.meta.url), "utf8"));
  const i18n = await load("../src/i18n/index.ts", {
    react,
    "expo-localization": { getLocales: () => [] },
    "../utils/brand": brand,
    "./en.json": en,
  });
  const { value } = i18n.LocaleProvider({ children: null });
  const text = () => i18n.t("upload.share_confirm_msg", { filename: "DocuElevate manual.pdf" });
  assert.match(text(), /DocuElevate manual\.pdf.* to DocuElevate\?/);
  value.setProductName("Acme");
  assert.match(text(), /DocuElevate manual\.pdf.* to Acme\?/);
  value.setProductName(null);
  assert.match(text(), /to DocuElevate\?/);
});

/** Storage and files of a phone. `online` can be switched off. */
function phone() {
  const data = new Map();
  const files = new Map();
  const state = { online: true, status: 200 };
  const storage = {
    getItem: async (key) => data.get(key) ?? null,
    setItem: async (key, value) => void data.set(key, value),
    removeItem: async (key) => void data.delete(key),
  };
  const disk = {
    documentDirectory: "file:///docs/",
    downloadAsync: async (url, target) => {
      if (!state.online) throw new TypeError("Network request failed");
      files.set(target, url);
      return { status: state.status };
    },
    getInfoAsync: async (uri) => ({ exists: files.has(uri) }),
    deleteAsync: async (uri) => void files.delete(uri),
  };
  return { data, files, state, store: new LookStore(storage, disk) };
}

const yes = () => true;
const save = (store, look, isCurrent = yes) => store.save("me", "https://docs.example", "acme", look, isCurrent);

test("the look and its logo are there again without a connection, but not for another account", async () => {
  const { store, state, files } = phone();
  const shown = await save(store, mapLook(ACME));
  assert.equal(files.get(shown.logoUri), `https://docs.example${LOGO}`);
  state.online = false;
  assert.deepEqual(await store.read("me"), { ...shown, tribeId: "acme" });
  assert.equal(await store.read("somebody else"), null);
});

test("an error page is not kept as the logo", async () => {
  for (const change of [{ status: 404 }, { online: false }]) {
    const { store, state, files } = phone();
    Object.assign(state, change);
    assert.equal((await save(store, mapLook(ACME))).logoUri, `https://docs.example${LOGO}`);
    assert.equal(files.size, 0);
    assert.equal((await store.read("me")).logoUri, null);
  }
});

test("a new logo replaces the old file, and signing out removes everything", async () => {
  const { store, files, data } = phone();
  await save(store, mapLook(ACME));
  const next = await save(store, mapLook({ ...ACME, logo_url: `/branding/${"b".repeat(32)}` }));
  assert.deepEqual([...files.keys()], [next.logoUri]);
  await store.forget();
  assert.equal(files.size + data.size, 0);
});

test("an answer that arrives after the sign-out is not saved", async () => {
  const { store, files, data } = phone();
  let current = true;
  const late = save(store, mapLook(ACME), () => current);
  current = false;
  assert.equal(await late, null);
  await store.forget();
  assert.equal(files.size + data.size, 0);
});

test("damaged storage counts as nothing kept", async () => {
  const { store, data } = phone();
  data.set(LOOK_KEY, "{");
  assert.equal(await store.read("me"), null);
});

async function client(status, body = {}) {
  const requests = [];
  const { default: api } = await load("../src/services/api.ts", {
    "expo-secure-store": { getItemAsync: async () => "de_token", setItemAsync: async () => {} },
    "../utils/brand": brand,
    "./apiError": apiError,
  });
  globalThis.fetch = async (url, options) => {
    requests.push({ url, ...options });
    return { ok: status < 400, status, json: async () => body };
  };
  return { api, requests };
}

test("the question names the Tribe it is about, whatever the lists show", async () => {
  const { api, requests } = await client(200, ACME);
  api.showTribe("bolt");
  assert.equal((await api.getLook("acme")).name, "Acme Archive");
  await api.getLook(null);
  assert.deepEqual(requests.map(({ headers }) => headers["X-DocuElevate-Tribe"]), ["acme", undefined]);
});

test("older servers have the built-in look, a lost connection is reported", async () => {
  assert.deepEqual(await (await client(404)).api.getLook(null), NO_LOOK);
  await assert.rejects((await client(500)).api.getLook(null));
});
