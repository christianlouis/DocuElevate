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
import { listFromNotificationData } from "../utils/attention";

Notifications.setNotificationHandler({
  handleNotification: async () => ({
    shouldShowAlert: true,
    shouldPlaySound: true,
    shouldSetBadge: true,
    shouldShowBanner: true,
    shouldShowList: true,
  }),
});

/**
 * Return the file ID carried by a notification (the server sends `file_id`
 * with "document processed" and "processing failed" events), or null.
 */
export function fileIdFromNotificationData(data: unknown): number | null {
  if (!data || typeof data !== "object") return null;
  const raw = (data as Record<string, unknown>).file_id;
  const id = typeof raw === "string" ? Number(raw) : raw;
  return typeof id === "number" && Number.isInteger(id) && id > 0 ? id : null;
}

/**
 * Open what a tapped notification is about: the "Needs you" list when the
 * push names one, otherwise the document.
 */
function openNotification(response: Notifications.NotificationResponse): void {
  const data = response.notification.request.content.data;
  const list = listFromNotificationData(data);
  if (list !== null) {
    router.push({ pathname: "/(tabs)/attention", params: { list } });
    return;
  }
  const fileId = fileIdFromNotificationData(data);
  if (fileId === null) return;
  router.push({ pathname: "/(tabs)/file-detail", params: { id: String(fileId) } });
}

export function usePushNotifications(isAuthenticated: boolean) {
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
}
