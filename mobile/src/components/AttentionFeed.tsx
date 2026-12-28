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
import api from "../services/api";
import { captureDocument, ensureLocalUri, pickFiles, pickPhotos, type PickedDocument } from "../services/documentInput";
import { onNotificationAnswer } from "../services/notificationAnswers";
import { DISMISS, OPEN_WEB, OWN_WORDS, openTarget, type Answer, type Question, type QuestionList } from "../utils/conversation";
import { ApiError, userMessage } from "../utils/errors";
import { webUrl } from "../utils/webLinks";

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
  const { accent } = useColors();
  const router = useRouter();
  const { lang } = useLocale();
  const [list, setList] = useState<QuestionList | null>(null);
  const [supported, setSupported] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [answerError, setAnswerError] = useState<string | null>(null);
  const requestId = useRef(0);

  const load = useCallback(async () => {
    const id = ++requestId.current;
    try {
      const data = await api.getQuestions(lang, first);
      if (id !== requestId.current) return;
      setSupported(data !== null);
      onSupported(data !== null);
      setList(data);
      setLoadError(null);
    } catch (err: unknown) {
      if (id === requestId.current) setLoadError(userMessage(err, "attention.load_failed"));
    }
    // `tapped` is a dependency so that a second tap on the same push loads anew.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [first, tapped, lang, onSupported]);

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
      if (rest.length === 0 && total > 0) void load();
      onChange();
    },
    [list, load, onChange, say]
  );

  const open = useCallback(
    (question: Question) => {
      const target = openTarget(question);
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
  const question = list?.questions[0];
  const waiting = (list?.total ?? 0) - 1;

  return (
    <View style={styles.feed}>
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
            <ActivityIndicator style={styles.sending} color={accent} accessibilityLabel={t("attention.sending")} />
          )}
        </View>
      ))}

      {loadError ? (
        <View style={styles.bubble}>
          <Text style={styles.replyText}>{loadError}</Text>
          <Pressable style={styles.quiet} onPress={() => void load()} accessibilityRole="button">
            <Text style={styles.quietText}>{t("common.retry")}</Text>
          </Pressable>
        </View>
      ) : null}
      {!list && !loadError ? <ActivityIndicator color={accent} style={styles.sending} /> : null}

      {question ? (
        <Appear key={question.id}>
          <QuestionBubble question={question} busy={busy} onAnswer={answer} onOpen={open} onLook={look} />
          {answerError ? <Text style={styles.error}>{answerError}</Text> : null}
          {waiting > 0 ? (
            <Text style={styles.waiting}>
              {waiting === 1 ? t("attention.one_more") : t("attention.many_more", { count: String(waiting) })}
            </Text>
          ) : null}
        </Appear>
      ) : null}
      {list && !question && list.total === 0 ? (
        <View style={styles.bubble}>
          <Text style={styles.replyText}>{t("attention.feed_empty")}</Text>
        </View>
      ) : null}

      <Pressable
        style={({ pressed }) => [styles.send, pressed && styles.pressed]}
        onPress={chooseDocument}
        accessibilityRole="button"
      >
        <Ionicons name="camera-outline" size={20} color={accent} />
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
    "url" in target ? null : { edit: "attention.correct", delivery: "attention.per_storage", file: "attention.open_document" }[target.screen];
  const since = question.stillOpenSince ? new Date(question.stillOpenSince) : null;

  return (
    <View>
      <View style={styles.bubble}>
        {fromAssistant ? (
          <Text style={styles.note}>
            {question.agentName
              ? t("attention.asked_by", { name: question.agentName })
              : t("attention.asked_by_assistant")}
          </Text>
        ) : null}
        <Text style={styles.questionText} accessibilityRole="header">
          {question.text}
        </Text>
        {question.background ? <Text style={styles.known}>{question.background}</Text> : null}
        {question.lines.map((line, index) => (
          <Text key={index} style={styles.known}>
            {line}
          </Text>
        ))}
        {question.reason && !question.recommended ? <Text style={styles.known}>{question.reason}</Text> : null}
        {since && !Number.isNaN(since.getTime()) ? (
          <Text style={styles.note}>{t("attention.still_open", { date: since.toLocaleDateString(lang) })}</Text>
        ) : null}
        {question.thumbnail && question.fileId !== null ? (
          <Pressable
            onPress={() => onLook(question)}
            accessibilityRole="imagebutton"
            accessibilityLabel={t("attention.show_document")}
          >
            <Thumbnail fileId={question.fileId} />
          </Pressable>
        ) : null}
      </View>

      <View style={styles.answers}>
        {question.webOnly ? (
          <Pressable style={styles.answer} onPress={() => onOpen(question)} accessibilityRole="link">
            <Text style={styles.answerText}>{t("attention.answer_on_web")}</Text>
          </Pressable>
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
  return <Image source={source} style={styles.thumbnail} resizeMode="contain" onError={() => setFailed(true)} />;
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

const useStyles = themed(({ accent, accentSoft }) => ({
  feed: { marginBottom: 20 },
  bubble: {
    alignSelf: "flex-start",
    maxWidth: "92%",
    backgroundColor: "#fff",
    borderRadius: 16,
    borderBottomLeftRadius: 4,
    padding: 14,
    marginBottom: 8,
  },
  past: { backgroundColor: "#f3f4f6" },
  pastText: { fontSize: 14, color: "#4b5563", lineHeight: 20 },
  replyText: { fontSize: 15, color: "#111827", lineHeight: 21 },
  questionText: { fontSize: 17, color: "#111827", lineHeight: 24, fontWeight: "600" },
  note: { fontSize: 13, color: "#4b5563", marginVertical: 2, lineHeight: 18 },
  thumbnail: {
    width: 150,
    height: 200,
    marginTop: 10,
    borderRadius: 6,
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: "#d1d5db",
    backgroundColor: "#f9fafb",
  },
  mine: {
    alignSelf: "flex-end",
    maxWidth: "85%",
    backgroundColor: accent,
    borderRadius: 16,
    borderBottomRightRadius: 4,
    paddingHorizontal: 14,
    paddingVertical: 10,
    marginBottom: 8,
  },
  mineText: { fontSize: 15, color: "#fff", lineHeight: 21 },
  sending: { alignSelf: "flex-start", margin: 12 },
  answers: { gap: 8, marginBottom: 8 },
  option: {
    backgroundColor: "#fff",
    borderRadius: 14,
    borderWidth: 1.5,
    borderColor: "#d1d5db",
    paddingHorizontal: 16,
    paddingVertical: 11,
    minHeight: 48,
    justifyContent: "center",
  },
  optionBest: { borderColor: accent, backgroundColor: accentSoft },
  optionTop: { flexDirection: "row", flexWrap: "wrap", alignItems: "center", columnGap: 10, rowGap: 4 },
  optionLabel: { flexShrink: 1, color: "#111827", fontWeight: "600", fontSize: 16 },
  best: {
    overflow: "hidden",
    borderRadius: 10,
    paddingHorizontal: 9,
    paddingVertical: 2,
    backgroundColor: accent,
    color: "#fff",
    fontSize: 12,
    fontWeight: "600",
  },
  consequence: { fontSize: 14, color: "#4b5563", marginTop: 2, lineHeight: 19 },
  known: { fontSize: 14, color: "#4b5563", marginTop: 4, lineHeight: 20 },
  answer: {
    backgroundColor: accent,
    borderRadius: 22,
    borderWidth: 1,
    borderColor: accent,
    paddingHorizontal: 18,
    minHeight: 44,
    justifyContent: "center",
  },
  answerText: { color: "#fff", fontWeight: "600", fontSize: 15 },
  pressed: { opacity: 0.6 },
  words: { gap: 8, marginBottom: 8, alignItems: "flex-start" },
  input: {
    alignSelf: "stretch",
    backgroundColor: "#fff",
    borderWidth: 1,
    borderColor: "#d1d5db",
    borderRadius: 12,
    paddingHorizontal: 12,
    paddingVertical: 10,
    minHeight: 66,
    fontSize: 16,
    textAlignVertical: "top",
  },
  later: { flexDirection: "row", flexWrap: "wrap", alignItems: "center", columnGap: 16 },
  laterLabel: { fontSize: 13, color: "#4b5563" },
  quiet: { minHeight: 44, justifyContent: "center" },
  quietText: { fontSize: 14, color: accent, fontWeight: "600" },
  waiting: { fontSize: 13, color: "#4b5563", marginTop: 4 },
  error: { color: "#b91c1c", fontSize: 14, marginVertical: 6, lineHeight: 20 },
  send: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 8,
    minHeight: 48,
    marginTop: 14,
    borderRadius: 12,
    borderWidth: 1,
    borderColor: accent,
    backgroundColor: "#fff",
  },
  sendText: { color: accent, fontSize: 15, fontWeight: "600" },
}));
