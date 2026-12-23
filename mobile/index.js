// Background tasks must be defined before anything else runs, also when iOS starts the app without a screen.
import "./src/backgroundSync";
import "./src/services/notificationAnswers";
import "expo-router/entry";
