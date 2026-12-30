/**
 * Logo of the service a document is filed in. The pictures come from the web interface
 * (scripts/service_logos.py); everything without a logo gets a plain icon.
 */

import { Ionicons } from "@expo/vector-icons";
import React from "react";
import { Image, View, type ImageSourcePropType } from "react-native";

const SIZE = 22;

const LOGOS: Record<string, ImageSourcePropType> = {
  amazon_s3: require("../../assets/services/amazon_s3.png"),
  box: require("../../assets/services/box.png"),
  dropbox: require("../../assets/services/dropbox.png"),
  google_drive: require("../../assets/services/google_drive.png"),
  hetzner: require("../../assets/services/hetzner.png"),
  nextcloud: require("../../assets/services/nextcloud.png"),
  notion: require("../../assets/services/notion.png"),
  onedrive: require("../../assets/services/onedrive.png"),
  paperless: require("../../assets/services/paperless.png"),
};

const ICONS: Record<string, keyof typeof Ionicons.glyphMap> = {
  email: "mail-outline",
  icloud: "logo-apple",
  s3: "server-outline",
  s3_secondary: "server-outline",
  ftp: "server-outline",
  sftp: "server-outline",
  webdav: "server-outline",
};

/** Decoration: the name of the place always stands next to it. An older server sends no `brand`, only `kind`. */
export default function ServiceLogo({ brand, kind }: { brand?: string | null; kind?: string | null }) {
  const key = brand ?? kind ?? "";
  const logo = LOGOS[key];
  return (
    <View style={{ width: SIZE, marginRight: 10 }} accessible={false} importantForAccessibility="no-hide-descendants">
      {logo ? (
        <Image source={logo} style={{ width: SIZE, height: SIZE }} resizeMode="contain" />
      ) : (
        <Ionicons name={ICONS[key] ?? "cloud-upload-outline"} size={SIZE} color="#374151" />
      )}
    </View>
  );
}
