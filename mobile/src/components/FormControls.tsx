/**
 * Small form building blocks shared by the sign-up and onboarding screens,
 * so both use the same look for labels, inputs, checkboxes and buttons.
 */

import { Ionicons } from "@expo/vector-icons";
import React from "react";
import { themed, useColors } from "../context/BrandContext";
import {
  ActivityIndicator,
  Pressable,
  Text,
  TextInput,
  type TextInputProps,
  View,
} from "react-native";

export const colors = {
  text: "#111827",
  textMuted: "#6b7280",
  border: "#d1d5db",
  background: "#f9fafb",
  error: "#b91c1c",
  errorSoft: "#fef2f2",
};

/** Text input with a visible label above it (placeholders vanish while typing). */
export function LabeledInput({ label, ...props }: TextInputProps & { label: string }): React.ReactElement {
  const styles = useStyles();
  return (
    <View style={styles.field}>
      <Text style={styles.label}>{label}</Text>
      <TextInput
        style={styles.input}
        placeholderTextColor="#9ca3af"
        accessibilityLabel={label}
        {...props}
      />
    </View>
  );
}

/** Checkbox or radio row with a real icon and a 44 pt touch target. */
export function ChoiceRow({
  label,
  checked,
  onPress,
  kind = "checkbox",
}: {
  label: string;
  checked: boolean;
  onPress: () => void;
  kind?: "checkbox" | "radio";
}): React.ReactElement {
  const styles = useStyles();
  const { accent } = useColors();
  const icon =
    kind === "radio"
      ? checked
        ? "radio-button-on"
        : "radio-button-off"
      : checked
        ? "checkbox"
        : "square-outline";
  return (
    <Pressable
      style={styles.choiceRow}
      onPress={onPress}
      accessibilityRole={kind}
      accessibilityState={{ checked }}
      accessibilityLabel={label}
    >
      <Ionicons name={icon} size={24} color={checked ? accent : colors.textMuted} />
      <Text style={styles.choiceText}>{label}</Text>
    </Pressable>
  );
}

/** Filled main action button with a loading state. */
export function PrimaryButton({
  title,
  onPress,
  disabled,
  loading,
}: {
  title: string;
  onPress: () => void;
  disabled?: boolean;
  loading?: boolean;
}): React.ReactElement {
  const styles = useStyles();
  const inactive = disabled || loading;
  return (
    <Pressable
      style={({ pressed }) => [styles.button, inactive && styles.buttonDisabled, pressed && !inactive && styles.pressed]}
      onPress={onPress}
      disabled={inactive}
      accessibilityRole="button"
      accessibilityLabel={title}
      accessibilityState={{ disabled: !!inactive, busy: !!loading }}
    >
      {loading ? <ActivityIndicator color="#fff" /> : <Text style={styles.buttonText}>{title}</Text>}
    </Pressable>
  );
}

/** Text-only secondary action. */
export function LinkButton({ title, onPress }: { title: string; onPress: () => void }): React.ReactElement {
  const styles = useStyles();
  return (
    <Pressable style={styles.linkButton} onPress={onPress} accessibilityRole="link" accessibilityLabel={title}>
      <Text style={styles.linkText}>{title}</Text>
    </Pressable>
  );
}

/** Inline error box. Renders nothing for an empty message. */
export function ErrorBox({ message }: { message: string }): React.ReactElement | null {
  const styles = useStyles();
  if (!message) return null;
  return (
    <View style={styles.errorBox} accessibilityRole="alert">
      <Ionicons name="alert-circle-outline" size={18} color={colors.error} />
      <Text style={styles.errorText}>{message}</Text>
    </View>
  );
}

const useStyles = themed(({ accent }) => ({
  field: { gap: 6 },
  label: { fontSize: 14, fontWeight: "600", color: "#374151" },
  input: {
    borderWidth: 1,
    borderColor: colors.border,
    borderRadius: 10,
    paddingHorizontal: 12,
    paddingVertical: 12,
    fontSize: 16,
    color: colors.text,
    backgroundColor: "#ffffff",
    minHeight: 48,
  },
  choiceRow: { flexDirection: "row", alignItems: "center", gap: 10, minHeight: 44, paddingVertical: 4 },
  choiceText: { flex: 1, fontSize: 15, color: colors.text, lineHeight: 21 },
  button: {
    backgroundColor: accent,
    borderRadius: 10,
    minHeight: 50,
    alignItems: "center",
    justifyContent: "center",
    paddingHorizontal: 16,
  },
  buttonDisabled: { opacity: 0.5 },
  pressed: { opacity: 0.85 },
  buttonText: { color: "#ffffff", fontSize: 16, fontWeight: "700" },
  linkButton: { minHeight: 44, alignItems: "center", justifyContent: "center", paddingHorizontal: 8 },
  linkText: { color: accent, fontSize: 15 },
  errorBox: {
    flexDirection: "row",
    alignItems: "flex-start",
    gap: 8,
    backgroundColor: colors.errorSoft,
    borderRadius: 10,
    padding: 12,
  },
  errorText: { flex: 1, color: colors.error, fontSize: 14, lineHeight: 20 },
}));
