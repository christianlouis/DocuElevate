/**
 * Entry point of the build for the App Store pictures only: signs in to store/server.mjs and goes where it says.
 * The released app starts with ../index.js and contains nothing of this.
 */
import { router } from "expo-router";
import * as SecureStore from "expo-secure-store";

const SERVER = "http://localhost:8099";

function follow() {
  SecureStore.setItem("de_base_url", SERVER);
  SecureStore.setItem("de_api_token", "demo");
  SecureStore.setItem("de_owner_id", "anna");
  let current = "";
  setInterval(async () => {
    try {
      const { scene } = await (await fetch(`${SERVER}/scene`)).json();
      if (scene === current) return;
      router.navigate(scene);
      current = scene;
      await fetch(`${SERVER}/scene?shown=${encodeURIComponent(scene)}`);
    } catch {
      // The app or the server is not ready yet.
    }
  }, 500);
}

follow();
require("../index.js");
