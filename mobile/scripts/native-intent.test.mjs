import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const intent = await readFile(new URL("../app/+native-intent.tsx", import.meta.url), "utf8");
const notFound = await readFile(new URL("../app/+not-found.tsx", import.meta.url), "utf8");

// Strip the TypeScript annotation so the hook can run under plain Node.
const source = intent
  .replace(/export function redirectSystemPath\(\{ path \}: \{ path: string; initial: boolean \}\): string/, "function redirectSystemPath({ path })")
  .concat("\nexport { redirectSystemPath };\n");
const { redirectSystemPath } = await import(`data:text/javascript,${encodeURIComponent(source)}`);

test("shared file URLs never reach the router", () => {
  const urls = [
    "file:///private/var/mobile/Containers/Data/Application/AB/Documents/Inbox/Rechnung.pdf",
    "file:///private/var/mobile/Containers/Data/Application/AB/Documents/Inbox/Amex%20Kontoauszug%2010%25%20%23Dez.pdf",
    "file:///private/var/mobile/Containers/Data/Application/AB/Documents/Inbox/a%ZZ?x=1#y.pdf",
    "FILE:///tmp/x.pdf",
    "content://com.example.provider/document/1",
  ];
  for (const path of urls) assert.equal(redirectSystemPath({ path, initial: true }), "/");
});

test("app deep links keep their path", () => {
  for (const path of ["docuelevate://callback?code=1", "docuelevate://qr-login?token=x", "/files"]) {
    assert.equal(redirectSystemPath({ path, initial: false }), path);
  }
});

test("not-found screen redirects declaratively instead of navigating in an effect", () => {
  assert.match(notFound, /<Redirect href="\/" \/>/);
  assert.doesNotMatch(notFound, /useRouter|useEffect/);
});
