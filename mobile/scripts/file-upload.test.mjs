import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

async function transpile(path) {
  const source = await readFile(new URL(path, import.meta.url), "utf8");
  return ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}

function run(js, modules) {
  const module = { exports: {} };
  const fakeRequire = (name) => {
    if (name in modules) return modules[name];
    throw new Error(`unexpected import ${name}`);
  };
  new Function("module", "exports", "require", js)(module, module.exports, fakeRequire);
  return module.exports;
}

const apiError = run(await transpile("../src/services/apiError.ts"), {});
const uploadJs = await transpile("../src/services/fileUpload.ts");

/** Fake expo-file-system/legacy that records calls and answers uploads with `response`. */
function fakeFileSystem(response) {
  const calls = [];
  return {
    calls,
    cacheDirectory: "file:///cache/",
    FileSystemUploadType: { BINARY_CONTENT: 0, MULTIPART: 1 },
    FileSystemSessionType: { BACKGROUND: 0, FOREGROUND: 1 },
    makeDirectoryAsync: async (uri, options) => void calls.push(["mkdir", uri, options]),
    copyAsync: async (options) => void calls.push(["copy", options.from, options.to]),
    uploadAsync: async (url, uri, options) => {
      calls.push(["upload", url, uri, options]);
      if (response instanceof Error) throw response;
      return response;
    },
    createUploadTask: (url, uri, options, onProgress) => ({
      uploadAsync: async () => {
        calls.push(["upload", url, uri, options]);
        onProgress({ totalBytesSent: 5, totalBytesExpectedToSend: 10 });
        return response;
      },
    }),
    deleteAsync: async (uri) => void calls.push(["delete", uri]),
  };
}

function load(response) {
  const fs = fakeFileSystem(response);
  const api = run(uploadJs, { "expo-file-system/legacy": fs, "./apiError": apiError });
  return { api, fs };
}

test("uploads the file natively as multipart under its real name and cleans up", async () => {
  const { api, fs } = load({ status: 200, body: '{"task_id":"t1","status":"queued"}' });
  const result = await api.uploadMultipart({
    url: "https://example.test/api/ui-upload",
    fileUri: "file:///cache/1700000000000_Scan_2026-12-14_02-20.pdf",
    filename: "Scan 2026-12-14 02-20.pdf",
    mimeType: "application/pdf",
    headers: { Authorization: "Bearer de_x" },
  });
  assert.deepEqual(result, { task_id: "t1", status: "queued" });

  const [mkdir, copy, upload, del] = fs.calls;
  assert.equal(mkdir[0], "mkdir");
  const folder = mkdir[1];
  assert.match(folder, /^file:\/\/\/cache\/upload-\d+-[a-z0-9]+\/$/);
  assert.deepEqual(copy, ["copy", "file:///cache/1700000000000_Scan_2026-12-14_02-20.pdf", `${folder}Scan%202026-12-14%2002-20.pdf`]);
  assert.equal(upload[1], "https://example.test/api/ui-upload");
  assert.equal(upload[2], `${folder}Scan%202026-12-14%2002-20.pdf`);
  assert.equal(upload[3].uploadType, 1);
  assert.equal(upload[3].fieldName, "file");
  assert.equal(upload[3].mimeType, "application/pdf");
  assert.equal(upload[3].httpMethod, "POST");
  assert.deepEqual(upload[3].headers, { Authorization: "Bearer de_x" });
  assert.deepEqual(del, ["delete", folder]);
});

test("a non-2xx response throws ApiError with the server detail, and the copy is still removed", async () => {
  const { api, fs } = load({ status: 400, body: '{"detail":"File type not allowed"}' });
  await assert.rejects(
    api.uploadMultipart({ url: "u", fileUri: "file:///a.exe", filename: "a.exe" }),
    (err) => err instanceof apiError.ApiError && err.status === 400 && err.message === "File type not allowed",
  );
  assert.equal(fs.calls.at(-1)[0], "delete");
  assert.equal(fs.calls[2][3].mimeType, "application/octet-stream");

  const proxy = load({ status: 413, body: "<html>too large</html>" });
  await assert.rejects(
    proxy.api.uploadMultipart({ url: "u", fileUri: "file:///a.pdf", filename: "a.pdf" }),
    (err) => err.status === 413 && err.message === "HTTP 413",
  );
});

test("a network failure is passed through and the copy is removed", async () => {
  const { api, fs } = load(new Error("The Internet connection appears to be offline."));
  await assert.rejects(api.uploadMultipart({ url: "u", fileUri: "file:///a.pdf", filename: "a.pdf" }), /offline/);
  assert.equal(fs.calls.at(-1)[0], "delete");
});

test("filenames are made safe for the path and the multipart header", () => {
  const { api } = load({ status: 200, body: "" });
  assert.equal(api.uploadFilename('a/b\\c"d\ne.pdf'), "a_b_c_d_e.pdf");
  assert.equal(api.uploadFilename("Übersicht März.pdf"), "Übersicht März.pdf");
  assert.equal(api.uploadFilename("..hidden"), "hidden");
  assert.equal(api.uploadFilename("   "), "upload");
});

test("reports how much of the file is sent, and treats a cancelled upload as an error", async () => {
  const options = { url: "https://example.test/x", fileUri: "file:///a.pdf", filename: "a.pdf", mimeType: "application/pdf" };
  const shares = [];
  const { api } = load({ status: 200, body: "{}" });
  await api.uploadMultipart({ ...options, onSent: (share) => shares.push(share) });
  assert.deepEqual(shares, [0.5]);
  const cancelled = load(null);
  await assert.rejects(cancelled.api.uploadMultipart({ ...options, onSent: () => {} }));
  assert.equal(cancelled.fs.calls.at(-1)[0], "delete");
});
