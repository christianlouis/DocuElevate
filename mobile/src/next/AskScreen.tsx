/** Question screen of the new interface: one letter, one question, big answers (#1759). */

import { Ionicons } from "@expo/vector-icons";
import { useFocusEffect, useLocalSearchParams, useRouter } from "expo-router";
import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AccessibilityInfo,
  Alert,
  AppState,
  Modal,
  Pressable,
  ScrollView,
  Text,
  View,
} from "react-native";
import { useSafeAreaInsets } from "react-native-safe-area-context";
import { themed, useColors } from "../context/BrandContext";
import { ChoiceRow } from "../components/FormControls";
import { useInterface } from "../context/InterfaceContext";
import { t, useLocale } from "../i18n";
import { useBlock } from "../hooks/useBlock";
import api from "../services/api";
import { blockState } from "../utils/block";
import { UNDO_MS } from "../utils/pendingAnswer";
import { answers, listenForFailures, type Answer } from "./answers";
import type { Mark, PageQuestion, Person, Question, QuestionsData, WhoQuestion } from "./types";
import { Button, counted, guarded, LoadError, Loading, Paper, personColor, Progress, useScreenData } from "./ui";

function headingOf(question: Question): string {
  if (question.kind === "who") return t("next.ask_assign_person");
  if (question.missing_page) return t("next.page_n", { n: String(question.missing_page) });
  return counted("next.page", Math.max(question.missing, 1));
}

function AskScreen() {
  const { kind } = useLocalSearchParams<{ kind?: string }>();
  const load = useCallback(async () => {
    await answers.flush();
    return api.getLetterQuestions(kind);
  }, [kind]);
  const { data, error, reload } = useScreenData(load);
  if (!data) return error ? <LoadError message={error} onRetry={() => void reload()} /> : <Loading />;
  return <Questions data={data} reload={reload} />;
}

function Questions({ data, reload }: { data: QuestionsData; reload: () => Promise<void> }) {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { home } = useInterface();
  const insets = useSafeAreaInsets();
  const [open, setOpen] = useState(data.questions);
  const [answered, setAnswered] = useState(0);
  const { done, add, restart } = useBlock("ask");
  const [notice, setNotice] = useState<{ text: string; answer?: Answer } | null>(null);
  const [others, setOthers] = useState<WhoQuestion | null>(null);
  const loaded = useRef(data);
  useLocale();

  // Every load brings the questions that are really open.
  useEffect(() => {
    if (loaded.current === data) return;
    loaded.current = data;
    setOpen(data.questions);
    setAnswered(0);
  }, [data]);

  useEffect(() => {
    if (!notice) return;
    AccessibilityInfo.announceForAccessibility(notice.text);
    const timer = setTimeout(() => setNotice((current) => (current === notice ? null : current)), UNDO_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  const putBack = useCallback((answer: Answer) => {
    setOpen((current) => [answer.question, ...current]);
    setAnswered((count) => count - 1);
    add(-1);
  }, [add]);

  // Leaving the screen or the app is an answer to "do you want to take it back?".
  useFocusEffect(
    useCallback(() => {
      listenForFailures((answer, alreadyAnswered) => {
        if (!alreadyAnswered) putBack(answer);
        setNotice({ text: t(alreadyAnswered ? "next.gone" : "errors.generic") });
      });
      const subscription = AppState.addEventListener("change", (state) => {
        if (state !== "background") return;
        setNotice(null);
        void answers.flush();
      });
      return () => {
        subscription.remove();
        listenForFailures(null);
        setNotice(null);
        void answers.flush();
      };
    }, [putBack])
  );

  function settle(answer: Answer, text: string) {
    setOpen((current) => current.filter((one) => one !== answer.question));
    setAnswered((count) => count + 1);
    add(1);
    answers.hold(answer);
    setNotice({ text, answer });
  }

  function give(question: WhoQuestion, people: Person[], everyone = false) {
    const names = people.map((person) => person.name).join(", ");
    settle({ question, people, everyone }, everyone ? t("next.given_all") : t("next.given", { name: names }));
  }

  function undo() {
    const answer = answers.undo();
    if (answer) putBack(answer);
    setNotice(null);
  }

  function rescan() {
    const text = [t("next.rescan_text"), t(data.rescan_replaces ? "next.rescan_replaces" : "next.rescan_manual")];
    Alert.alert(t("next.rescan_title"), text.join(" "), [
      { text: t("common.cancel"), style: "cancel" },
      { text: t("next.rescan_go"), onPress: () => router.navigate("/(tabs)/") },
    ]);
  }

  const block = blockState(done, data.total - answered);
  const question = block.left > 0 ? open[0] : undefined;
  return (
    <View style={styles.screen}>
      {question ? (
        <ScrollView key={`${question.kind}-${question.file_id}`} contentContainerStyle={styles.content}>
          {question.kind === "who" ? <WhoDesk question={question} /> : <PageDesk question={question} />}
          <View style={styles.body}>
            <Progress block={block} />
            <Text style={styles.heading} accessibilityRole="header">
              {headingOf(question)}
            </Text>
            {question.kind === "who" ? (
              <WhoAnswers question={question} give={give} openOthers={() => setOthers(question)} />
            ) : (
              <>
                <Text style={styles.why}>
                  {question.total
                    ? t("next.page_why", {
                        title: question.title,
                        pages: String(question.pages),
                        total: String(question.total),
                      })
                    : t("next.page_why_short", { title: question.title })}
                </Text>
                <View style={styles.words}>
                  <Word text={t("next.rescan")} size={36} onPress={rescan} />
                  <Word
                    text={t("next.keep")}
                    size={36}
                    onPress={() => settle({ question, people: null, everyone: false }, t("next.kept"))}
                  />
                </View>
              </>
            )}
          </View>
        </ScrollView>
      ) : (
        <View style={styles.end}>
          <Ionicons name="checkmark-circle" size={64} color={palette.blue} />
          <Text style={[styles.heading, styles.centered]} accessibilityRole="header">
            {t(block.following > 0 ? "next.block_finished" : "next.all_answered")}
          </Text>
          {block.following > 0 ? (
            <Button
              title={
                block.following === 1 ? t("next.block_next_one") : t("next.block_next", { count: String(block.following) })
              }
              onPress={() => {
                restart();
                void reload();
              }}
            />
          ) : (
            <Button title={t("next.home")} onPress={() => router.navigate(home)} />
          )}
        </View>
      )}
      {notice && (
        <View style={[styles.strip, { marginBottom: Math.max(insets.bottom, 12) }]}>
          <Text style={styles.stripText}>{notice.text}</Text>
          {notice.answer && (
            <Pressable style={styles.undo} onPress={undo} accessibilityRole="button">
              <Text style={styles.undoText}>{t("next.undo")}</Text>
            </Pressable>
          )}
        </View>
      )}
      {others && (
        <Others
          question={others}
          close={() => setOthers(null)}
          give={(people, everyone) => {
            setOthers(null);
            give(others, people, everyone);
          }}
        />
      )}
    </View>
  );
}

// ---------------------------------------------------------------------------
// The letter on the desk
// ---------------------------------------------------------------------------

function OpenLetter({ fileId, children }: { fileId: number; children: React.ReactNode }) {
  const router = useRouter();
  return (
    <Pressable
      onPress={() => router.push({ pathname: "/(tabs)/file-detail", params: { id: String(fileId) } })}
      accessibilityRole="button"
      accessibilityLabel={t("next.zoom")}
    >
      {children}
    </Pressable>
  );
}

function WhoDesk({ question }: { question: WhoQuestion }) {
  const styles = useStyles();
  const [mark, setMark] = useState<Mark | null>(null);
  const printed = question.reasons.some((reason) => reason.value);
  useEffect(() => {
    if (!printed) return;
    let current = true;
    // Nothing on the page to mark: the sentence below says why.
    api.getMark(question.file_id).then((place) => current && setMark(place), () => undefined);
    return () => {
      current = false;
    };
  }, [printed, question.file_id]);
  return (
    <View style={styles.desk}>
      <OpenLetter fileId={question.file_id}>
        <Paper fileId={question.file_id} width={900} style={styles.bigPaper}>
          {mark && (
            <View
              style={[
                styles.spot,
                { left: `${mark.left}%`, top: `${mark.top}%`, width: `${mark.width}%`, height: `${mark.height}%` },
              ]}
            />
          )}
        </Paper>
      </OpenLetter>
    </View>
  );
}

/** The gap lies between the pages next to it; when nobody knows where it is, after the first ones. */
function PageDesk({ question }: { question: PageQuestion }) {
  const styles = useStyles();
  const { pages, missing_page: missing, file_id: fileId } = question;
  const place = missing ? Math.min(missing, pages + 1) : Math.min(pages, 2) + 1;
  const before = place > 1 ? place - 1 : null;
  const after = place <= pages ? place : null;
  return (
    <View style={[styles.desk, styles.fan]}>
      {before && (
        <OpenLetter fileId={fileId}>
          <Paper fileId={fileId} page={before} width={400} style={styles.fanPaper} />
        </OpenLetter>
      )}
      <View style={[styles.fanPaper, styles.absent]}>
        {missing && <Text style={styles.absentPage}>{t("next.page_short", { n: String(missing) })}</Text>}
        <Text style={styles.absentText}>{t("next.absent")}</Text>
      </View>
      {after && (
        <OpenLetter fileId={fileId}>
          <Paper fileId={fileId} page={after} width={400} style={styles.fanPaper} />
        </OpenLetter>
      )}
    </View>
  );
}

// ---------------------------------------------------------------------------
// Answers
// ---------------------------------------------------------------------------

function Word({ text, label, color, size, onPress }: {
  text: string;
  label?: string;
  color?: string;
  size: number;
  onPress: () => void;
}) {
  const styles = useStyles();
  const { next: palette } = useColors();
  const { paper, ink } = color ? personColor(color) : { paper: palette.yellow, ink: palette.ink };
  return (
    <Pressable style={styles.word} onPress={onPress} accessibilityRole="button" accessibilityLabel={label ?? text}>
      <View style={[styles.wordMark, { backgroundColor: paper }]} />
      <Text
        style={[styles.wordText, { color: ink, fontSize: size, lineHeight: size * 1.18 }]}
        numberOfLines={1}
        adjustsFontSizeToFit
        maxFontSizeMultiplier={1.3}
      >
        {text}
      </Text>
    </Pressable>
  );
}

function WhoAnswers({ question, give, openOthers }: {
  question: WhoQuestion;
  give: (question: WhoQuestion, people: Person[]) => void;
  openOthers: () => void;
}) {
  const styles = useStyles();
  const shown = question.likely.length ? question.likely : question.members;
  const why = question.reasons.map((one) => t(`next.why_${one.signal}`, { value: one.value, name: one.name }));
  const longest = Math.max(...shown.map((person) => person.name.length), 0);
  const size = shown.length > 5 ? 28 : shown.length > 3 || longest > 14 ? 36 : longest > 9 ? 44 : 58;
  return (
    <>
      <Text style={styles.why}>{question.likely.length ? why.join(" ") : t("next.nobody")}</Text>
      <View style={styles.words}>
        {shown.map((person) => (
          <Word
            key={person.id}
            text={person.name}
            label={t("next.for", { name: person.name })}
            color={person.color}
            size={size}
            onPress={() => give(question, [person])}
          />
        ))}
      </View>
      <Pressable style={styles.else} onPress={openOthers} accessibilityRole="button">
        <Text style={styles.why}>
          {t("next.or_for")} <Text style={styles.elseLink}>{t("next.someone_else")}</Text>
        </Text>
      </Pressable>
    </>
  );
}

function Others({ question, close, give }: {
  question: WhoQuestion;
  close: () => void;
  give: (people: Person[], everyone: boolean) => void;
}) {
  const styles = useStyles();
  // In the order of the taps: the letter belongs to the first person.
  const [chosen, setChosen] = useState<Person[]>([]);
  const insets = useSafeAreaInsets();
  return (
    <Modal visible transparent animationType="slide" onRequestClose={close}>
      <Pressable style={styles.shade} onPress={close} accessibilityLabel={t("common.cancel")} />
      <View style={[styles.sheet, { paddingBottom: Math.max(insets.bottom, 20) }]} accessibilityViewIsModal>
        <Text style={styles.sheetTitle} accessibilityRole="header">
          {t("next.others_title")}
        </Text>
        <Text style={styles.why}>{t("next.others_text")}</Text>
        <ScrollView style={styles.people}>
          {question.members.map((person) => (
            <ChoiceRow
              key={person.id}
              label={person.name}
              checked={chosen.includes(person)}
              onPress={() =>
                setChosen((current) =>
                  current.includes(person) ? current.filter((one) => one !== person) : [...current, person]
                )
              }
            />
          ))}
        </ScrollView>
        {chosen.length > 0 && <Button title={t("next.give")} onPress={() => give(chosen, false)} />}
        <Button title={t("next.everyone")} quiet onPress={() => give([], true)} />
        <Button title={t("common.cancel")} quiet onPress={close} />
      </View>
    </Modal>
  );
}

const useStyles = themed(({ next: palette }) => ({
  screen: { flex: 1, backgroundColor: "#fff" },
  content: { paddingBottom: 120 },
  desk: { height: 300, backgroundColor: palette.yellow, alignItems: "center", overflow: "hidden", paddingTop: 18 },
  bigPaper: { width: 262, transform: [{ rotate: "-1.4deg" }] },
  spot: { position: "absolute", backgroundColor: "#ffcc3999", borderRadius: 6 },
  fan: { flexDirection: "row", alignItems: "center", justifyContent: "center", gap: 10, paddingTop: 0 },
  fanPaper: { width: 108, aspectRatio: 1 / Math.SQRT2 },
  absent: {
    borderWidth: 2,
    borderStyle: "dashed",
    borderColor: palette.ink,
    borderRadius: 3,
    alignItems: "center",
    justifyContent: "center",
  },
  absentPage: { color: palette.ink, fontSize: 18, fontWeight: "700" },
  absentText: { color: palette.ink, fontSize: 16 },
  body: { padding: 20, gap: 8 },
  heading: { color: palette.ink, fontSize: 30, lineHeight: 36, fontWeight: "700", letterSpacing: -0.9 },
  centered: { textAlign: "center" },
  why: { color: palette.muted, fontSize: 17, lineHeight: 24 },
  words: { alignItems: "flex-start", gap: 10, marginTop: 12 },
  word: { maxWidth: "100%", minHeight: 48, justifyContent: "center" },
  wordMark: { position: "absolute", left: -7, right: -7, bottom: 0, height: "50%" },
  wordText: { fontWeight: "800", letterSpacing: -1.5 },
  else: { minHeight: 48, justifyContent: "center", marginTop: 8 },
  elseLink: { color: palette.ink, fontWeight: "700", textDecorationLine: "underline", textDecorationColor: palette.yellow },
  end: { flex: 1, alignItems: "center", justifyContent: "center", gap: 20, padding: 32 },
  strip: {
    position: "absolute",
    left: 12,
    right: 12,
    bottom: 0,
    minHeight: 56,
    flexDirection: "row",
    alignItems: "center",
    gap: 12,
    paddingLeft: 18,
    paddingRight: 8,
    borderRadius: 16,
    backgroundColor: palette.ink,
  },
  stripText: { flex: 1, color: "#fff", fontSize: 16, paddingVertical: 12 },
  undo: { minHeight: 48, paddingHorizontal: 12, justifyContent: "center" },
  undoText: { color: "#ffdc75", fontSize: 16, fontWeight: "700" },
  shade: { flex: 1, backgroundColor: "#10254366" },
  sheet: { gap: 12, padding: 20, borderTopLeftRadius: 26, borderTopRightRadius: 26, backgroundColor: "#fff" },
  sheetTitle: { color: palette.ink, fontSize: 24, fontWeight: "700", letterSpacing: -0.6 },
  people: { maxHeight: 300 },
}));

export default guarded("ask", AskScreen);
