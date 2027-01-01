/**
 * Stands in for a DocuElevate server while the App Store pictures are taken: invented data, no network.
 *
 * `GET /scene` names the place the app has to show, `POST /scene?to=…` changes it (see entry.js and take.sh).
 */
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { answer } from "./demo-data.mjs";

const lang = process.env.STORE_LANG === "en" ? "en" : "de";
let scene = "/(tabs)/start";
let shown = "";

createServer(async (request, response) => {
  const url = new URL(request.url, "http://localhost");
  // Only the preview of the pictures in a browser asks for this; the simulator does not.
  response.setHeader("Access-Control-Allow-Origin", "http://localhost:8098");
  response.setHeader("Access-Control-Allow-Credentials", "true");
  response.setHeader("Access-Control-Allow-Headers", "authorization,content-type,accept-language,x-docuelevate-tribe");
  response.setHeader("Access-Control-Allow-Methods", "GET,POST,PATCH,PUT,DELETE");
  if (request.method === "OPTIONS") return response.writeHead(204).end();
  const json = (data, status = 200) =>
    response.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(data));
  if (url.pathname === "/scene") {
    if (request.method === "POST") scene = url.searchParams.get("to") ?? scene;
    if (url.searchParams.has("shown")) shown = url.searchParams.get("shown");
    return json({ scene, shown });
  }
  const picture = /^\/api\/files\/(\d+)\/(?:pages\/\d+\/)?thumbnail$/.exec(url.pathname);
  if (picture) {
    const image = await readFile(new URL(`letters/${lang}-${picture[1]}.png`, import.meta.url));
    return response.writeHead(200, { "Content-Type": "image/png" }).end(image);
  }
  const data = answer(url.pathname, url.searchParams, lang);
  if (data === undefined) console.log("no demo data:", request.method, request.url);
  return data === undefined ? json({ detail: "not in the demo" }, 404) : json(data);
}).listen(Number(process.env.STORE_PORT ?? 8099), "127.0.0.1");
