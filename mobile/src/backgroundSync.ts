/**
 * The task iOS runs to look for new documents in the phone folders while the
 * app is closed (#1520). It is defined at the top level and imported by index.js,
 * because iOS can start the app for it without showing any screen.
 */

import * as BackgroundTask from "expo-background-task";
import * as TaskManager from "expo-task-manager";
import { runBackgroundSync } from "./services/folderRuntime";

const TASK_NAME = "docuelevate-folder-sync";
/** Earliest repeat in minutes. iOS picks the real time, often at night or while charging. */
const MINIMUM_INTERVAL = 60;

TaskManager.defineTask(TASK_NAME, async () => {
  try {
    await runBackgroundSync();
    return BackgroundTask.BackgroundTaskResult.Success;
  } catch {
    return BackgroundTask.BackgroundTaskResult.Failed;
  }
});

/** Ask iOS for background runs while there are folders, and stop asking when there are none. */
export async function setBackgroundSync(wanted: boolean): Promise<void> {
  try {
    const registered = await TaskManager.isTaskRegisteredAsync(TASK_NAME);
    if (wanted && !registered) {
      await BackgroundTask.registerTaskAsync(TASK_NAME, { minimumInterval: MINIMUM_INTERVAL });
    } else if (!wanted && registered) {
      await BackgroundTask.unregisterTaskAsync(TASK_NAME);
    }
  } catch {
    // Not available here (simulator, Expo Go): the folders are still scanned when the app opens.
  }
}
