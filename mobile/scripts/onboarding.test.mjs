import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

const LEAVE = "onboarding.change_account";

/** Draw the setup screen once with a small stand-in for React; returns its elements and what it called. */
async function draw({ user, saving = false }) {
  const source = await readFile(new URL("../src/screens/OnboardingScreen.tsx", import.meta.url), "utf8");
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React },
  }).outputText;
  const calls = [];
  const elements = [];
  const react = {
    __esModule: true,
    default: {
      Fragment: "Fragment",
      createElement: (type, props, ...children) => {
        const element = { type, props: props ?? {}, children: children.flat() };
        elements.push(element);
        return element;
      },
    },
    // While saving, every switch of the screen that starts as false is on.
    useState: (initial) => [saving && initial === false ? true : initial, () => {}],
    useEffect: () => {},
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
    "expo-router": { useRouter: () => ({ replace: () => calls.push("route") }) },
    "../components/FormControls": {
      ...names(["ChoiceRow", "ErrorBox", "LabeledInput", "LinkButton", "PrimaryButton"]),
      colors: {},
    },
    "../context/AuthContext": { useAuth: () => ({ user, signOut: async () => void calls.push("signOut") }) },
    "../context/InterfaceContext": { useInterface: () => ({ home: "/(tabs)/" }) },
    "../i18n": { t: (key, params) => (params ? `${key} ${Object.values(params)}` : key), useLocale: () => {} },
    "../services/api": {
      __esModule: true,
      default: new Proxy({}, { get: (_, name) => () => calls.push(name) }),
    },
  };
  const module = { exports: {} };
  new Function("module", "exports", "require", js)(module, module.exports, (name) => modules[name] ?? {});
  module.exports.default();
  const texts = elements.filter((element) => element.type === "Text").flatMap((element) => element.children);
  return { calls, texts, leave: elements.find((element) => element.props.title === LEAVE) };
}

test("the account setup can be left without saving anything", async () => {
  const { calls, leave } = await draw({ user: { email: null, display_name: "Alex" } });
  leave.props.onPress();
  assert.deepEqual(calls, ["signOut"]);
});

test("the account setup names the account that is signed in", async () => {
  const name = async (user) => (await draw({ user })).texts.find((text) => String(text).includes("signed_in_as"));
  assert.equal(await name({ email: "a@b.test", display_name: "Alex" }), "onboarding.signed_in_as a@b.test");
  assert.equal(await name({ email: null, display_name: "Alex" }), "onboarding.signed_in_as Alex");
  assert.equal(await name({ email: null, display_name: null }), undefined);
});

test("nobody is signed out while the setup is being saved", async () => {
  const { calls, leave } = await draw({ user: { email: "a@b.test" }, saving: true });
  leave.props.onPress();
  assert.deepEqual(calls, []);
});
