import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import test from "node:test";
import ts from "typescript";

const require = createRequire(import.meta.url);
const { PDFDocument } = require("pdf-lib");

// 60 x 90 px red JPEG.
const JPEG_BASE64 =
  "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABALDA4MChAODQ4SERATGCgaGBYWGDEjJR0oOjM9PDkzODdASFxOQERXRTc4UG1RV19iZ2hnPk1xeXBkeFxlZ2P/2wBDARESEhgVGC8aGi9jQjhCY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2P/wAARCABaADwDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDAooorgPrQooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAP/2Q==";

const source = await readFile(new URL("../src/services/documentScanner.ts", import.meta.url), "utf8");
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

/** Load documentScanner.ts with an in-memory file system and a fake scanner. */
function load({ scanner, files = new Map(), manipulator } = {}) {
  const deleted = [];
  const fileSystem = {
    cacheDirectory: "file:///cache/",
    EncodingType: { Base64: "base64" },
    readAsStringAsync: async (uri) => {
      if (!files.has(uri)) throw new Error(`missing ${uri}`);
      return files.get(uri);
    },
    writeAsStringAsync: async (uri, data) => void files.set(uri, data),
    deleteAsync: async (uri) => void deleted.push(uri),
  };
  const fakeRequire = (name) => {
    if (name === "pdf-lib") return require("pdf-lib");
    if (name === "expo-file-system/legacy") return fileSystem;
    if (name === "expo-image-manipulator") {
      if (!manipulator) throw new Error("Cannot find native module 'ExpoImageManipulator'");
      return manipulator;
    }
    if (name === "react-native-document-scanner-plugin") {
      if (!scanner) throw new Error("TurboModuleRegistry.getEnforcing(...): 'DocumentScanner' could not be found");
      return { default: scanner };
    }
    throw new Error(`unexpected import ${name}`);
  };
  const module = { exports: {} };
  // Same realm as pdf-lib: its instanceof checks fail across vm contexts.
  new Function("module", "exports", "require", js)(module, module.exports, fakeRequire);
  return { api: module.exports, files, deleted };
}

test("scanned pages become one PDF with one page each, and the page images are removed", async () => {
  const files = new Map([
    ["file:///tmp/page1.jpg", JPEG_BASE64],
    ["file:///tmp/page2.jpg", JPEG_BASE64],
  ]);
  const scanner = { scanDocument: async () => ({ status: "success", scannedImages: ["/tmp/page1.jpg", "file:///tmp/page2.jpg"] }) };
  const { api, deleted } = load({ scanner, files });

  const scan = await api.scanDocumentToPdf();
  assert.match(scan.filename, /^Scan \d{4}-\d{2}-\d{2} \d{2}-\d{2}\.pdf$/);
  assert.ok(scan.uri.startsWith("file:///cache/"));
  const pdf = await PDFDocument.load(Buffer.from(files.get(scan.uri), "base64"));
  assert.equal(pdf.getPageCount(), 2);
  const { width, height } = pdf.getPage(0).getSize();
  assert.equal(Math.round(height), 842);
  assert.equal(Math.round(width), 561);
  assert.deepEqual(deleted.sort(), ["file:///tmp/page1.jpg", "file:///tmp/page2.jpg"]);
});

/** Fake expo-image-manipulator: records resizes and "saves" a copy of the page. */
function fakeManipulator(files, { width = 3024, height = 4032, fail = false } = {}) {
  const calls = [];
  let saved = 0;
  return {
    calls,
    SaveFormat: { JPEG: "jpeg" },
    ImageManipulator: {
      manipulate(uri) {
        let size = { width, height };
        return {
          resize(target) {
            calls.push({ uri, resize: target });
            size = target;
            return this;
          },
          async renderAsync() {
            if (fail) throw new Error("render failed");
            return {
              ...size,
              async saveAsync(options) {
                calls.push({ uri, save: options });
                const out = `file:///cache/shrunk${++saved}.jpg`;
                files.set(out, files.get(uri));
                return { uri: out };
              },
              release() {},
            };
          },
          release() {},
        };
      },
    },
  };
}

test("scanned pages are downscaled and recompressed before they go into the PDF", async () => {
  const files = new Map([["file:///tmp/page1.jpg", JPEG_BASE64]]);
  const manipulator = fakeManipulator(files);
  const scanner = { scanDocument: async () => ({ status: "success", scannedImages: ["/tmp/page1.jpg"] }) };
  const { api, deleted } = load({ scanner, files, manipulator });

  const scan = await api.scanDocumentToPdf();
  assert.ok(scan);
  assert.deepEqual(manipulator.calls[0], { uri: "file:///tmp/page1.jpg", resize: { width: 1650, height: 2200 } });
  assert.equal(manipulator.calls[1].save.compress, api.PAGE_JPEG_QUALITY);
  assert.equal(manipulator.calls[1].save.format, "jpeg");
  // Both the original page and the shrunk copy are cleaned up.
  assert.deepEqual(deleted.sort(), ["file:///cache/shrunk1.jpg", "file:///tmp/page1.jpg"]);
});

test("a small page is only recompressed, and a failing manipulator keeps the original page", async () => {
  const files = new Map([["file:///tmp/page1.jpg", JPEG_BASE64]]);
  const small = fakeManipulator(files, { width: 1000, height: 1400 });
  assert.equal(await load({ files, manipulator: small }).api.shrinkPage("file:///tmp/page1.jpg"), "file:///cache/shrunk1.jpg");
  assert.equal(small.calls.filter((c) => c.resize).length, 0);

  const broken = fakeManipulator(files, { fail: true });
  assert.equal(await load({ files, manipulator: broken }).api.shrinkPage("file:///tmp/page1.jpg"), "file:///tmp/page1.jpg");
});

test("a cancelled scan uploads nothing", async () => {
  const { api } = load({ scanner: { scanDocument: async () => ({ status: "cancel" }) } });
  assert.equal(await api.scanDocumentToPdf(), null);
});

test("a build without the native scanner reports ScannerUnavailableError instead of crashing", async () => {
  const { api } = load();
  await assert.rejects(api.scanDocumentToPdf(), (error) => error.name === "ScannerUnavailableError");
});

test("helpers", () => {
  const { api } = load();
  assert.equal(api.toFileUri("/var/a.jpg"), "file:///var/a.jpg");
  assert.equal(api.toFileUri("file:///var/a.jpg"), "file:///var/a.jpg");
  assert.equal(api.scanFilename(new Date(2026, 11, 3, 9, 5)), "Scan 2026-12-03 09-05.pdf");
  assert.deepEqual(api.pageSize(1000, 500), { width: 842, height: 421 });
  assert.equal(api.shrinkSize(2000, 1500), null);
  assert.deepEqual(api.shrinkSize(4032, 3024), { width: 2200, height: 1650 });
});
