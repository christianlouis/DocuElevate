import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const SERVER = {
  local_signup: true,
  smtp_configured: true,
  terms_version: "1",
  privacy_version: "2",
  terms_url: "/terms",
  privacy_url: "/privacy",
};

/** The sign-up screen on a small stand-in for React that keeps its state between two drawings. */
async function screen(capabilities) {
  const source = await readFile(new URL("../src/screens/SignupScreen.tsx", import.meta.url), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React },
  }).outputText;
  const state = [];
  const sent = [];
  let elements = [];
  let slot = 0;
  const react = {
    __esModule: true,
    default: {
      createElement: (type, props, ...children) => {
        elements.push({ type, props: props ?? {}, children });
        return elements.at(-1);
      },
    },
    useState: (initial) => {
      const mine = slot++;
      if (!(mine in state)) state[mine] = initial;
      return [state[mine], (next) => (state[mine] = next)];
    },
    useEffect: (effect) => void effect(),
  };
  const names = (list) => Object.fromEntries(list.map((name) => [name, name]));
  const modules = {
    react,
    "react-native": {
      ...names(["KeyboardAvoidingView", "ScrollView", "Text", "View"]),
      Platform: { OS: "ios" },
      StyleSheet: { create: (styles) => styles },
    },
    "react-native-safe-area-context": names(["SafeAreaView"]),
    "expo-router": { useRouter: () => ({ replace: () => {}, back: () => {} }) },
    "../components/FormControls": {
      ...names(["ChoiceRow", "ErrorBox", "LabeledInput", "LinkButton", "PrimaryButton"]),
      colors: {},
    },
    "../i18n": { useLocale: () => {}, t: (key) => key },
    "../services/api": {
      __esModule: true,
      default: {
        authCapabilities: async () => capabilities,
        init: async () => {},
        signup: async (data) => {
          sent.push(data);
          return { email_verification_required: true };
        },
      },
    },
    "../utils/errors": { userMessage: (error) => String(error) },
  };
  const module = { exports: {} };
  const now = (work) => (void work(), 0);
  new Function("module", "exports", "require", "setTimeout", "clearTimeout", js)(
    module, module.exports, (name) => modules[name] ?? {}, now, () => {}
  );
  const draw = async () => {
    slot = 0;
    elements = [];
    module.exports.default();
    await new Promise((done) => setImmediate(done));
  };
  await draw(); // asks the server
  await draw();
  const input = (label) => elements.find(({ type, props }) => type === "LabeledInput" && props.label === label);
  return {
    sent,
    input,
    text: () => elements.flatMap(({ type, children }) => (type === "Text" ? children : [])),
    async fill(values) {
      for (const [label, value] of Object.entries(values)) input(label).props.onChangeText(value);
      if (!elements.find(({ type }) => type === "ChoiceRow").props.checked) {
        elements.find(({ type }) => type === "ChoiceRow").props.onPress();
      }
      await draw();
    },
    async submit() {
      elements.find(({ type }) => type === "PrimaryButton").props.onPress();
      await new Promise((done) => setImmediate(done));
    },
  };
}

const PERSON = {
  "signup.email": "tine@example.org",
  "signup.username": "tine",
  "signup.password": "long enough",
  "signup.confirm": "long enough",
};

test("a server that asks for a code gets it", async () => {
  const app = await screen({ ...SERVER, invite_code_required: true });
  assert.ok(app.text().includes("signup.invite_code_hint"));
  await app.fill(PERSON);
  await app.submit();
  assert.equal(app.sent.length, 0, "nothing is sent without the code");
  await app.fill({ "signup.invite_code": " SPRING " });
  await app.submit();
  assert.equal(app.sent[0].invite_code, "SPRING");
});

test("without that answer the screen is as before", async () => {
  for (const answer of [SERVER, { ...SERVER, invite_code_required: false }]) {
    const app = await screen(answer);
    assert.equal(app.input("signup.invite_code"), undefined);
    await app.fill(PERSON);
    await app.submit();
    assert.equal(app.sent.length, 1);
    assert.ok(!("invite_code" in app.sent[0]));
  }
});

test("closed sign-up explains the invitation instead of showing a dead form", async () => {
  const app = await screen({ ...SERVER, local_signup: false });
  assert.ok(app.text().includes("signup.closed"));
  assert.equal(app.input("signup.email"), undefined);
  assert.notEqual(app.input("login.server_url"), undefined);
});
