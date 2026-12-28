/**
 * MetadataForm – the fields of a document that people correct by hand:
 * title, sender, date, type and tags.  Used by the review screen and by the
 * "Edit" button of the file detail screen.
 */

import DateTimePicker from "@react-native-community/datetimepicker";
import React, { useState } from "react";
import { Platform, Pressable, Text, View } from "react-native";
import { themed } from "../context/BrandContext";
import { t } from "../i18n";
import { isIsoDate, toIsoDate, type MetadataFields } from "../utils/metadata";
import { LabeledInput } from "./FormControls";

interface Props {
  value: MetadataFields;
  onChange: (next: MetadataFields) => void;
  editable?: boolean;
}

export default function MetadataForm({ value, onChange, editable = true }: Props): React.ReactElement {
  const styles = useStyles();
  const [picking, setPicking] = useState(false);
  const set = (key: keyof MetadataFields) => (text: string) => onChange({ ...value, [key]: text });
  const pickerDate = isIsoDate(value.date) ? new Date(`${value.date}T12:00:00`) : new Date();

  return (
    <View style={styles.form}>
      <LabeledInput label={t("metadata.title")} value={value.title} onChangeText={set("title")} editable={editable} />
      <LabeledInput label={t("metadata.sender")} value={value.sender} onChangeText={set("sender")} editable={editable} />
      <View style={styles.dateField}>
        <Text style={styles.label}>{t("metadata.date")}</Text>
        <Pressable
          style={styles.dateButton}
          onPress={() => setPicking((open) => !open)}
          disabled={!editable}
          accessibilityRole="button"
          accessibilityLabel={`${t("metadata.date")}: ${value.date || t("metadata.date_empty")}`}
        >
          <Text style={value.date ? styles.dateText : styles.datePlaceholder}>
            {value.date || t("metadata.date_empty")}
          </Text>
        </Pressable>
        {picking ? (
          <DateTimePicker
            value={pickerDate}
            mode="date"
            display={Platform.OS === "ios" ? "inline" : "default"}
            onChange={(event, picked) => {
              // Android closes its dialog itself; iOS stays open until tapped again.
              if (Platform.OS !== "ios") setPicking(false);
              if (event.type === "set" && picked) set("date")(toIsoDate(picked));
            }}
          />
        ) : null}
      </View>
      <LabeledInput
        label={t("metadata.document_type")}
        value={value.documentType}
        onChangeText={set("documentType")}
        editable={editable}
      />
      <LabeledInput
        label={t("metadata.tags")}
        value={value.tags}
        onChangeText={set("tags")}
        editable={editable}
        autoCapitalize="none"
        placeholder={t("metadata.tags_hint")}
      />
    </View>
  );
}

const useStyles = themed(({ next: palette }) => ({
  form: { gap: 16 },
  dateField: { gap: 7 },
  label: { fontSize: 15, fontWeight: "600", color: palette.ink },
  dateButton: {
    borderWidth: 1.5,
    borderColor: palette.edge,
    borderRadius: 15,
    paddingHorizontal: 14,
    minHeight: 52,
    justifyContent: "center",
    backgroundColor: "#fff",
  },
  dateText: { fontSize: 17, color: palette.ink },
  datePlaceholder: { fontSize: 17, color: palette.muted },
}));
