/**
 * usePushNotifications – register the device for push notifications.
 *
 * Requests the user's permission for notifications, obtains an Expo push
 * token, and registers it with the DocuElevate backend via
 * POST /api/mobile/register-device.
 *
 * This hook should be called once from the root component after the user has
 * successfully authenticated.
 */

import Constants from "expo-constants";
import { router } from "expo-router";
import * as Device from "expo-device";
import * as Notifications from "expo-notifications";
import { useCallback, useEffect, useRef } from "react";
import { Platform } from "react-native";
import api from "../services/api";
import { registerAnswerButtons } from "../services/notificationAnswers";
import { useLocale } from "../i18n";
import { notificationTarget } from "../utils/conversation";

Notifications.setNotificationHandler({
  handleNotification: async () => ({
    shouldShowAlert: true,
    shouldPlaySound: true,
    shouldSetBadge: true,
    shouldShowBanner: true,
    shouldShowList: true,
  }),
});

/** Open what a tapped notification is about: its question, a "Needs you" list or the document. */
function openNotification(response: Notifications.NotificationResponse): void {
  // Answer buttons are handled in services/notificationAnswers.ts and open nothing.
  if (response.actionIdentifier !== Notifications.DEFAULT_ACTION_IDENTIFIER) return;
  const target = notificationTarget(response.notification.request.content.data);
  if (!target) return;
  if (target.screen === "file") {
    router.push({ pathname: "/(tabs)/file-detail", params: { id: String(target.id) } });
    return;
  }
  router.push({
    pathname: "/(tabs)/attention",
    params: {
      item: target.item === undefined ? "" : String(target.item),
      list: target.list ?? "",
      // The same question may be tapped twice; the time makes the second tap a change as well.
      at: String(Date.now()),
    },
  });
}

export function usePushNotifications(isAuthenticated: boolean) {
  const { lang } = useLocale();
  const notificationListener = useRef<Notifications.Subscription | null>(null);
  const responseListener = useRef<Notifications.Subscription | null>(null);

  const registerForPushNotifications = useCallback(async () => {
    if (!Device.isDevice) {
      // Push tokens are not available in simulators.
      return;
    }

    if (Platform.OS === "android") {
      await Notifications.setNotificationChannelAsync("default", {
        name: "DocuElevate",
        // eslint-plugin-import cannot see enums re-exported through `export *` in SDK 58's build output.
        // eslint-disable-next-line import/namespace
        importance: Notifications.AndroidImportance.MAX,
        vibrationPattern: [0, 250, 250, 250],
        lightColor: "#1e40af",
      });
    }

    const { status: existingStatus } = await Notifications.getPermissionsAsync();
    let finalStatus = existingStatus;

    if (existingStatus !== "granted") {
      const { status } = await Notifications.requestPermissionsAsync();
      finalStatus = status;
    }

    if (finalStatus !== "granted") {
      // User declined – no push notifications
      return;
    }

    let projectId: string | undefined;
    try {
      projectId =
        Constants.expoConfig?.extra?.eas?.projectId ??
        Constants.easConfig?.projectId;
    } catch {
      // ignore
    }

    const tokenData = await Notifications.getExpoPushTokenAsync(
      projectId ? { projectId } : undefined
    );

    const pushToken = tokenData.data;
    const platform = Platform.OS as "ios" | "android" | "web";

    let deviceName = "Mobile App";
    try {
      deviceName = Device.modelName ?? Device.deviceName ?? "Mobile App";
    } catch {
      // ignore
    }

    try {
      await api.registerDevice({ push_token: pushToken, device_name: deviceName, platform });
    } catch {
      // Registration failure is non-fatal – the app still works without push.
    }
  }, []);

  useEffect(() => {
    if (!isAuthenticated) return;

    registerForPushNotifications();

    // Listen for incoming notifications while app is foregrounded
    notificationListener.current = Notifications.addNotificationReceivedListener((notification) => {
      console.log("Notification received:", notification.request.content.title);
    });

    // Listen for user taps on notifications
    responseListener.current = Notifications.addNotificationResponseReceivedListener(openNotification);

    // Cold start: the app was launched by tapping a notification.
    const launchResponse = Notifications.getLastNotificationResponse();
    if (launchResponse) {
      openNotification(launchResponse);
      // Do not open the same document again on the next sign-in.
      Notifications.clearLastNotificationResponse();
    }

    return () => {
      notificationListener.current?.remove();
      responseListener.current?.remove();
    };
  }, [isAuthenticated, registerForPushNotifications]);

  // The buttons on a notification speak the app's language.
  useEffect(() => {
    if (isAuthenticated) void registerAnswerButtons();
  }, [isAuthenticated, lang]);
}
