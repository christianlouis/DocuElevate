/**
 * AttentionFeed – "Needs you" as a conversation.
 *
 * Shows one open question at a time, the oldest first or the one of a tapped
 * push, with its answers as buttons.  After an answer one line says what
 * happened and the next question follows.  A document can be sent from here too.
 */

import { Ionicons } from "@expo/vector-icons";
import { useFocusEffect, useRouter } from "expo-router";
import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AccessibilityInfo,
  ActivityIndicator,
  Alert,
  Animated,
  AppState,
  Image,
  Linking,
  Pressable,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { getLanguage, t, useLocale } from "../i18n";
import { useBlock } from "../hooks/useBlock";
import { Button, counted, Progress, Seal } from "../next/ui";
import api from "../services/api";
import { captureDocument, ensureLocalUri, pickFiles, pickPhotos, type PickedDocument } from "../services/documentInput";
import { onNotificationAnswer } from "../services/notificationAnswers";
import {
  DISMISS,
  OPEN_WEB,
  OWN_WORDS,
  openTarget,
  type Answer,
  type Question,
  type QuestionList,
} from "../utils/conversation";
import { blockState } from "../utils/block";
import { ApiError, userMessage } from "../utils/errors";
import { webUrl } from "../utils/webLinks";
import VersionPair from "./VersionPair";

/** Earlier turns that stay on screen; older ones would only push the open question down. */
const KEPT_TURNS = 3;

interface Turn {
  key: string;
  /** The question; missing when the user sent a document. */
  question?: string;
  mine: string;
  reply: string | null;
}

export interface AttentionFeedProps {
  /** Question to show first, from a tapped push. */
  first?: number;
  /** Changes with every tap on a push, also for the same question. */
  tapped?: string;
  /** Called after an answer, so that the counts are read again. */
  onChange: () => void;
  /** Tells the screen whether the server knows this conversation. */
  onSupported: (supported: boolean) => void;
}

export default function AttentionFeed({ first, tapped, onChange, onSupported }: AttentionFeedProps) {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { lang } = useLocale();
  const [list, setList] = useState<QuestionList | null>(null);
  const [supported, setSupported] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [answerError, setAnswerError] = useState<string | null>(null);
  const requestId = useRef(0);
  const { done, add, restart } = useBlock("questions");
  /** The question that was opened to be settled on another screen or on the web page. */
  const elsewhere = useRef<number | null>(null);

  const load = useCallback(async () => {
    const id = ++requestId.current;
    try {
      const data = await api.getQuestions(lang, first);
      if (id !== requestId.current) return;
      setSupported(data !== null);
      onSupported(data !== null);
      setList(data);
      setLoadError(null);
      if (data && elsewhere.current !== null && !data.questions.some((one) => one.id === elsewhere.current)) {
        elsewhere.current = null;
        add(1);
      }
    } catch (err: unknown) {
      if (id === requestId.current) setLoadError(userMessage(err, "attention.load_failed"));
    }
    // `tapped` is a dependency so that a second tap on the same push loads anew.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [first, tapped, lang, onSupported, add]);

  // Also after coming back from a document or the web page, where the matter may have been settled.
  useFocusEffect(
    useCallback(() => {
      void load();
    }, [load])
  );
  useEffect(() => {
    const state = AppState.addEventListener("change", (next) => {
      if (next === "active") void load();
    });
    const stop = onNotificationAnswer(() => void load());
    return () => {
      state.remove();
      stop();
    };
  }, [load]);

  const say = useCallback((turn: Turn) => {
    setTurns((current) => [...current.filter((old) => old.key !== turn.key), turn].slice(-KEPT_TURNS));
    if (turn.reply) AccessibilityInfo.announceForAccessibility(turn.reply);
  }, []);

  /** Take the question off the list; the next one follows, from the server when the page is used up. */
  const settle = useCallback(
    (question: Question, mine: string, reply: string | null) => {
      say({ key: `q${question.id}:${Date.now()}`, question: question.text, mine, reply });
      const rest = (list?.questions ?? []).filter((other) => other.id !== question.id);
      const total = Math.max((list?.total ?? 1) - 1, rest.length);
      // An answer to a list that is still loading would be overwritten by it.
      requestId.current += 1;
      setList({ total, questions: rest });
      elsewhere.current = null;
      add(1);
      if (rest.length === 0 && total > 0) void load();
      onChange();
    },
    [add, list, load, onChange, say]
  );

  const open = useCallback(
    (question: Question) => {
      const target = openTarget(question);
      elsewhere.current = question.id;
      if ("url" in target) {
        const url = webUrl(api.getBaseUrl(), target.url);
        if (url) void Linking.openURL(url);
      } else if (target.screen === "edit") {
        router.push({
          pathname: "/(tabs)/metadata-edit",
          // Empty values, because the screen keeps the parameters of the document before.
          params: { id: String(target.fileId), item: "", question: String(question.id), why: question.reason },
        });
      } else if (target.screen === "delivery") {
        router.push({ pathname: "/(tabs)/attention", params: { list: "delivery", item: "", at: String(Date.now()) } });
      } else {
        router.push({ pathname: "/(tabs)/file-detail", params: { id: String(target.fileId) } });
      }
    },
    [router]
  );

  /** Show the letter itself; whoever only hands a letter on may not be able to open it. */
  const look = useCallback(
    (question: Question) => {
      if (question.fileId === null || question.kind === "assign_person") open(question);
      else router.push({ pathname: "/(tabs)/file-detail", params: { id: String(question.fileId) } });
    },
    [open, router]
  );

  const answer = useCallback(
    async (question: Question, key: string, label: string, text?: string, way?: Answer) => {
      if (way?.href) {
        const url = webUrl(api.getBaseUrl(), way.href);
        if (url) void Linking.openURL(url);
        return;
      }
      if (key === OPEN_WEB) {
        open(question);
        return;
      }
      setBusy(key);
      setAnswerError(null);
      try {
        if (way?.send) {
          await api.takeWay(way.send);
          settle(question, label, way.consequence ?? null);
        } else {
          settle(question, text ?? label, await api.answerQuestion(question.id, key, getLanguage(), text));
        }
      } catch (err: unknown) {
        // Settled elsewhere in the meantime, for example by mail: go on with the next one.
        if (err instanceof ApiError && (err.status === 409 || err.status === 404)) {
          settle(question, label, t("attention.already_settled"));
        } else {
          setAnswerError(userMessage(err, "attention.action_failed"));
        }
      } finally {
        setBusy(null);
      }
    },
    [open, settle]
  );

  const sendDocuments = useCallback(
    async (pick: () => Promise<PickedDocument[]>) => {
      for (const picked of await pick()) {
        const key = `d${Date.now()}:${picked.uri}`;
        say({ key, mine: picked.filename, reply: null });
        try {
          const uri = await ensureLocalUri(picked.uri, picked.filename);
          const response = await api.uploadFile(uri, picked.filename, picked.mimeType);
          const known = response.status === "duplicate";
          say({ key, mine: picked.filename, reply: t(known ? "attention.sent_known" : "attention.sent_ok") });
        } catch (err: unknown) {
          say({ key, mine: picked.filename, reply: userMessage(err, "upload.failed") });
        }
      }
    },
    [say]
  );

  const chooseDocument = useCallback(() => {
    Alert.alert(t("attention.send_document"), undefined, [
      {
        text: t("upload.camera"),
        onPress: () =>
          void sendDocuments(async () => {
            const scan = await captureDocument();
            return scan ? [scan] : [];
          }),
      },
      { text: t("upload.photos"), onPress: () => void sendDocuments(pickPhotos) },
      { text: t("upload.files"), onPress: () => void sendDocuments(pickFiles) },
      { text: t("common.cancel"), style: "cancel" },
    ]);
  }, [sendDocuments]);

  if (!supported) return null;
  const block = blockState(done, list?.total ?? 0);
  const next = list?.questions[0];
  // A tapped push shows its question, also when the block is done.
  const question = block.left > 0 || (first !== undefined && next?.id === first) ? next : undefined;
  const finished = list !== null && !question && block.size > 0;

  return (
    <View style={styles.feed}>
      {list ? (
        <Text style={styles.heading} accessibilityRole="header">
          {finished
            ? t("next.block_finished")
            : question
              ? counted("next.question", Math.max(block.left, 1))
              : t("attention.feed_empty")}
        </Text>
      ) : null}
      {list ? <Progress block={block} /> : null}
      {turns.map((turn) => (
        <View key={turn.key}>
          {turn.question ? (
            <View style={[styles.bubble, styles.past]}>
              <Text style={styles.pastText}>{turn.question}</Text>
            </View>
          ) : null}
          <View style={styles.mine}>
            <Text style={styles.mineText}>{turn.mine}</Text>
          </View>
          {turn.reply ? (
            <View style={styles.bubble}>
              <Text style={styles.replyText}>{turn.reply}</Text>
            </View>
          ) : turn.question ? null : (
            <ActivityIndicator
              style={styles.sending}
              color={palette.blue}
              accessibilityLabel={t("attention.sending")}
            />
          )}
        </View>
      ))}

      {loadError ? (
        <View style={styles.bubble}>
          <Text style={styles.replyText}>{loadError}</Text>
          <Pressable style={styles.link} onPress={() => void load()} accessibilityRole="button">
            <Text style={styles.linkText}>{t("common.retry")}</Text>
          </Pressable>
        </View>
      ) : null}
      {!list && !loadError ? <ActivityIndicator color={palette.blue} style={styles.sending} /> : null}

      {question ? (
        <Appear key={question.id}>
          <QuestionBubble question={question} busy={busy} onAnswer={answer} onOpen={open} onLook={look} />
          {answerError ? <Text style={styles.error}>{answerError}</Text> : null}
        </Appear>
      ) : null}
      {finished && block.following > 0 ? (
        <Button
          title={block.following === 1 ? t("next.block_next_one") : t("next.block_next", { count: String(block.following) })}
          onPress={restart}
        />
      ) : null}

      <Pressable
        style={({ pressed }) => [styles.send, pressed && styles.pressed]}
        onPress={chooseDocument}
        accessibilityRole="button"
      >
        <Ionicons name="camera-outline" size={22} color={palette.blue} />
        <Text style={styles.sendText}>{t("attention.send_document")}</Text>
      </Pressable>
    </View>
  );
}

function QuestionBubble({
  question,
  busy,
  onAnswer,
  onOpen,
  onLook,
}: {
  question: Question;
  busy: string | null;
  onAnswer: (question: Question, key: string, label: string, text?: string, way?: Answer) => Promise<void>;
  onOpen: (question: Question) => void;
  onLook: (question: Question) => void;
}) {
  const styles = useStyles();
  const [writing, setWriting] = useState(false);
  const [words, setWords] = useState("");
  const { lang } = useLocale();
  const fromAssistant = question.kind === "agent_question";
  const target = openTarget(question);
  const openLabel =
    "url" in target
      ? null
      : { edit: "attention.correct", delivery: "attention.per_storage", file: "attention.open_document" }[
          target.screen
        ];
  const since = question.stillOpenSince ? new Date(question.stillOpenSince) : null;

  return (
    <View>
      <View style={styles.card}>
        {fromAssistant ? (
          <Text style={styles.note}>
            {question.agentName
              ? t("attention.asked_by", { name: question.agentName })
              : t("attention.asked_by_assistant")}
          </Text>
        ) : null}
        <View style={styles.matter}>
          {question.thumbnail && question.fileId !== null && !question.versions ? (
            <Pressable
              onPress={() => onLook(question)}
              accessibilityRole="imagebutton"
              accessibilityLabel={t("attention.show_document")}
            >
              <Thumbnail fileId={question.fileId} />
            </Pressable>
          ) : null}
          <View style={styles.matterText}>
            <Text style={styles.questionText} accessibilityRole="header">
              {question.text}
            </Text>
            {question.background && !question.versions ? <Text style={styles.known}>{question.background}</Text> : null}
            {since && !Number.isNaN(since.getTime()) ? (
              <Text style={styles.note}>{t("attention.still_open", { date: since.toLocaleDateString(lang) })}</Text>
            ) : null}
          </View>
        </View>

        {question.versions ? <VersionPair versions={question.versions} /> : null}

        {question.lines.length || (question.reason && !question.recommended) ? (
          <View style={styles.facts}>
            {question.lines.map((line, index) => (
              <Text key={index} style={styles.fact}>
                {line}
              </Text>
            ))}
            {question.reason && !question.recommended ? <Text style={styles.fact}>{question.reason}</Text> : null}
          </View>
        ) : null}

        <View style={styles.answers}>
          {question.webOnly ? (
            <Button title={t("attention.answer_on_web")} onPress={() => onOpen(question)} />
          ) : (
            question.answers.map((option) => (
              <Pressable
                key={option.key}
                style={({ pressed }) => [
                  styles.option,
                  option.key === question.recommended && styles.optionBest,
                  (pressed || busy !== null) && styles.pressed,
                ]}
                disabled={busy !== null}
                onPress={() => void onAnswer(question, option.key, option.label, undefined, option)}
                accessibilityRole={option.href ? "link" : "button"}
                accessibilityState={{ disabled: busy !== null, busy: busy === option.key }}
              >
                <View style={styles.optionTop}>
                  <Text style={styles.optionLabel}>
                    {option.key === OPEN_WEB && openLabel ? t(openLabel) : option.label}
                  </Text>
                  {option.key === question.recommended ? (
                    <Text style={styles.best}>{t("attention.recommended")}</Text>
                  ) : null}
                </View>
                {option.consequence ? <Text style={styles.consequence}>{option.consequence}</Text> : null}
              </Pressable>
            ))
          )}
          {question.reason && question.recommended && !question.webOnly ? (
            <Text style={styles.consequence}>{t("attention.why", { reason: question.reason })}</Text>
          ) : null}
        </View>
      </View>

      {fromAssistant && !question.webOnly && writing ? (
        <View style={styles.words}>
          <TextInput
            style={styles.input}
            value={words}
            onChangeText={setWords}
            multiline
            maxLength={1000}
            autoFocus
            placeholder={t("attention.own_words")}
            accessibilityLabel={t("attention.own_words")}
          />
          <Pressable
            style={[styles.answer, (!words.trim() || busy !== null) && styles.pressed]}
            disabled={!words.trim() || busy !== null}
            onPress={() => void onAnswer(question, OWN_WORDS, words.trim(), words.trim())}
            accessibilityRole="button"
            accessibilityState={{ disabled: !words.trim() || busy !== null }}
          >
            <Text style={styles.answerText}>{t("attention.send")}</Text>
          </Pressable>
        </View>
      ) : null}

      <View style={styles.later}>
        {fromAssistant && !question.webOnly && !writing ? (
          <QuietButton label={t("attention.own_words")} disabled={busy !== null} onPress={() => setWriting(true)} />
        ) : null}
        {fromAssistant ? (
          <QuietButton
            label={t("attention.dismiss")}
            disabled={busy !== null}
            onPress={() => void onAnswer(question, DISMISS, t("attention.dismiss"))}
          />
        ) : null}
      </View>
      {question.later.length ? (
        <View style={styles.later}>
          <Text style={styles.laterLabel}>{t("attention.later")}</Text>
          {question.later.map((option) => (
            <QuietButton
              key={option.key}
              label={option.label}
              disabled={busy !== null}
              onPress={() => void onAnswer(question, option.key, option.label)}
            />
          ))}
        </View>
      ) : null}
    </View>
  );
}

function QuietButton({ label, disabled, onPress }: { label: string; disabled: boolean; onPress: () => void }) {
  const styles = useStyles();
  return (
    <Pressable
      style={({ pressed }) => [styles.quiet, (pressed || disabled) && styles.pressed]}
      disabled={disabled}
      onPress={onPress}
      accessibilityRole="button"
      accessibilityState={{ disabled }}
    >
      <Text style={styles.quietText}>{label}</Text>
    </Pressable>
  );
}

/** First page of the document; nothing when the server has no picture of it. */
function Thumbnail({ fileId }: { fileId: number }) {
  const styles = useStyles();
  const [source, setSource] = useState<{ uri: string; headers: Record<string, string> } | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    void api.getThumbnailRequest(fileId).then((request) => {
      if (!cancelled) setSource(request);
    });
    return () => {
      cancelled = true;
    };
  }, [fileId]);

  if (!source || failed) return null;
  return (
    <View style={styles.picture}>
      <Image source={source} style={styles.thumbnail} resizeMode="cover" onError={() => setFailed(true)} />
      <Seal />
    </View>
  );
}

/** Let the next question slide in, unless the phone is set to reduce motion. */
function Appear({ children }: { children: React.ReactNode }) {
  const [progress] = useState(() => new Animated.Value(0));

  useEffect(() => {
    let cancelled = false;
    void AccessibilityInfo.isReduceMotionEnabled()
      .catch(() => true)
      .then((reduced) => {
        if (!cancelled) {
          Animated.timing(progress, { toValue: 1, duration: reduced ? 0 : 220, useNativeDriver: true }).start();
        }
      });
    return () => {
      cancelled = true;
    };
  }, [progress]);

  const translateY = progress.interpolate({ inputRange: [0, 1], outputRange: [24, 0] });
  return <Animated.View style={{ opacity: progress, transform: [{ translateY }] }}>{children}</Animated.View>;
}

const useStyles = themed(({ next: palette }) => ({
  feed: { backgroundColor: palette.sky, paddingHorizontal: 14, paddingTop: 26, paddingBottom: 20 },
  heading: {
    color: palette.ink,
    fontSize: 31,
    lineHeight: 37,
    fontWeight: "700",
    letterSpacing: -1,
    textAlign: "center",
    marginBottom: 20,
  },
  bubble: {
    alignSelf: "flex-start",
    maxWidth: "92%",
    backgroundColor: "#fff",
    borderRadius: 18,
    borderBottomLeftRadius: 5,
    paddingHorizontal: 16,
    paddingVertical: 12,
    marginBottom: 10,
  },
  past: { opacity: 0.75 },
  pastText: { fontSize: 15, color: palette.muted, lineHeight: 21 },
  replyText: { fontSize: 16, color: palette.ink, lineHeight: 22 },
  mine: {
    alignSelf: "flex-end",
    maxWidth: "85%",
    backgroundColor: palette.blue,
    borderRadius: 18,
    borderBottomRightRadius: 5,
    paddingHorizontal: 16,
    paddingVertical: 11,
    marginBottom: 10,
  },
  mineText: { fontSize: 16, color: "#fff", lineHeight: 22 },
  sending: { alignSelf: "center", margin: 14 },
  card: {
    padding: 18,
    borderRadius: 26,
    backgroundColor: "#fff",
    shadowColor: "#0c4873",
    shadowOpacity: 0.18,
    shadowRadius: 18,
    shadowOffset: { width: 0, height: 10 },
    elevation: 4,
  },
  matter: { flexDirection: "row", alignItems: "center", marginBottom: 18 },
  matterText: { flex: 1 },
  questionText: { fontSize: 20, color: palette.ink, lineHeight: 26, fontWeight: "700", letterSpacing: -0.4 },
  note: { fontSize: 14, color: palette.muted, marginVertical: 4, lineHeight: 19 },
  known: { fontSize: 15, color: palette.muted, marginTop: 6, lineHeight: 21 },
  picture: { marginLeft: 4, marginRight: 24 },
  thumbnail: {
    width: 84,
    aspectRatio: 1 / Math.SQRT2,
    borderRadius: 4,
    borderWidth: 1,
    borderColor: palette.line,
    backgroundColor: "#fff",
    transform: [{ rotate: "-4deg" }],
  },
  facts: { gap: 6, marginBottom: 18, padding: 14, borderRadius: 16, backgroundColor: palette.pale },
  fact: { fontSize: 15, color: palette.ink, lineHeight: 21 },
  answers: { gap: 10 },
  option: {
    backgroundColor: "#fff",
    borderRadius: 16,
    borderWidth: 1.5,
    borderColor: palette.line,
    paddingHorizontal: 16,
    paddingVertical: 13,
    minHeight: 52,
    justifyContent: "center",
  },
  optionBest: { borderColor: palette.blue, backgroundColor: palette.pale },
  optionTop: { flexDirection: "row", flexWrap: "wrap", alignItems: "center", columnGap: 10, rowGap: 4 },
  optionLabel: { flexShrink: 1, color: palette.ink, fontWeight: "700", fontSize: 17, letterSpacing: -0.2 },
  best: {
    overflow: "hidden",
    borderRadius: 11,
    paddingHorizontal: 9,
    paddingVertical: 2,
    backgroundColor: palette.yellow,
    color: palette.ink,
    fontSize: 13,
    fontWeight: "600",
  },
  consequence: { fontSize: 15, color: palette.muted, marginTop: 3, lineHeight: 20 },
  answer: {
    alignSelf: "stretch",
    backgroundColor: palette.blue,
    borderRadius: 15,
    paddingHorizontal: 18,
    minHeight: 50,
    alignItems: "center",
    justifyContent: "center",
  },
  answerText: { color: "#fff", fontWeight: "600", fontSize: 17 },
  pressed: { opacity: 0.6 },
  words: { gap: 10, marginTop: 14 },
  input: {
    backgroundColor: "#fff",
    borderWidth: 1.5,
    borderColor: palette.edge,
    borderRadius: 15,
    paddingHorizontal: 14,
    paddingVertical: 12,
    minHeight: 80,
    fontSize: 17,
    color: palette.ink,
    textAlignVertical: "top",
  },
  later: { flexDirection: "row", flexWrap: "wrap", alignItems: "center", gap: 8, marginTop: 14 },
  laterLabel: { fontSize: 15, color: palette.skyText, marginLeft: 4 },
  quiet: {
    minHeight: 44,
    justifyContent: "center",
    paddingHorizontal: 14,
    borderRadius: 22,
    backgroundColor: "rgba(255, 255, 255, 0.75)",
  },
  quietText: { fontSize: 15, color: palette.ink, fontWeight: "600" },
  link: { minHeight: 44, justifyContent: "center" },
  linkText: { fontSize: 16, color: palette.blue, fontWeight: "600" },
  error: { color: palette.danger, fontSize: 15, marginTop: 10, lineHeight: 21 },
  send: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 8,
    minHeight: 50,
    marginTop: 18,
    borderRadius: 15,
    backgroundColor: "#fff",
  },
  sendText: { color: palette.blue, fontSize: 17, fontWeight: "600" },
}));
