/**
 * Answers given on the notification itself, without opening the app (#1588).
 *
 * Imported by index.js, so that the listener is there before any screen is:
 * iOS starts the app in the background for a tapped answer button.
 */

import * as Notifications from "expo-notifications";
import { router } from "expo-router";
import { AppState } from "react-native";
import { getLanguage, t } from "../i18n";
import { notificationAnswer, NOTIFICATION_CATEGORIES } from "../utils/conversation";
import api from "./api";
import { ApiError } from "./apiError";
import { withShortBackgroundTime } from "./folderRuntime";

const listeners = new Set<() => void>();

/** Call *listener* after an answer from a notification, so that an open screen can catch up. */
export function onNotificationAnswer(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Name the answer buttons in the app's language.  Safe to call again after a language switch. */
export async function registerAnswerButtons(): Promise<void> {
  for (const category of NOTIFICATION_CATEGORIES) {
    try {
      await Notifications.setNotificationCategoryAsync(
        category.id,
        category.answers.map((answer) => ({
          identifier: answer,
          buttonTitle: t(`attention.push_${answer}`),
          // The phone must be unlocked: whoever finds it on a table cannot answer for its owner.
          options: { opensAppToForeground: false, isAuthenticationRequired: true },
        }))
      );
    } catch {
      // Without buttons a tap still opens the question.
    }
  }
}

/** Open the question in the app, now or, while the app is in the background, with a notification. */
async function openQuestion(item: number): Promise<void> {
  if (AppState.currentState === "active") {
    router.push({ pathname: "/(tabs)/attention", params: { item: String(item), at: String(Date.now()) } });
    return;
  }
  await Notifications.scheduleNotificationAsync({
    content: { title: t("attention.push_failed_title"), body: t("attention.push_failed_body"), data: { item_id: item } },
    trigger: null,
  });
}

async function send(item: number, answer: string): Promise<void> {
  try {
    if (!api.getBaseUrl()) await api.loadFromStorage();
    await api.answerQuestion(item, answer, getLanguage());
  } catch (err: unknown) {
    // 409: answered elsewhere in the meantime, for example by mail. Nothing is left to do.
    if (!(err instanceof ApiError && err.status === 409)) await openQuestion(item);
  }
  listeners.forEach((listener) => listener());
}

const handled = new Set<string>();

function handleResponse(response: Notifications.NotificationResponse): void {
  const { request, date } = response.notification;
  const given = notificationAnswer(response.actionIdentifier, request.content.data);
  if (!given) return;
  // At a cold start the same response may arrive twice: as the last one and through the listener.
  const key = `${request.identifier}:${date}:${response.actionIdentifier}`;
  if (handled.has(key)) return;
  handled.add(key);
  Notifications.clearLastNotificationResponse();
  void withShortBackgroundTime(() => send(given.item, given.answer));
}

try {
  Notifications.addNotificationResponseReceivedListener(handleResponse);
  const last = Notifications.getLastNotificationResponse();
  if (last) handleResponse(last);
} catch {
  // Not available here (web, Expo Go).
}
