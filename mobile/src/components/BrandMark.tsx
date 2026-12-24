/** Logo of the own look, or its name when it has no logo (#1928). */

import React, { useEffect, useState } from "react";
import { Image, StyleSheet, Text, View, type ColorValue } from "react-native";
import { useBrand } from "../context/BrandContext";
import { rename } from "../utils/brand";

/** Uploaded logos are at most 640 x 192, see app/api/branding.py. */
const HEIGHT = 32;
const MAX_WIDTH = 190;

export function BrandMark({ color }: { color?: ColorValue }) {
  const { name, logoUri } = useBrand();
  // The logo that could not be shown, and the shape of the one that is.
  const [broken, setBroken] = useState<string | null>(null);
  const [ratio, setRatio] = useState(1);
  useEffect(() => {
    if (!logoUri) return;
    let current = true;
    Image.getSize(
      logoUri,
      (width, height) => {
        if (current && width && height) setRatio(width / height);
      },
      () => undefined // the picture itself reports that it cannot be shown
    );
    return () => {
      current = false;
    };
  }, [logoUri]);
  const label = rename("DocuElevate", name);
  if (!logoUri || broken === logoUri) {
    return (
      <Text style={[styles.name, { color }]} numberOfLines={1} accessibilityRole="header">
        {label}
      </Text>
    );
  }
  return (
    // On white like in the browser, because most logos are made for it and the header may have the colour of the logo.
    <View style={styles.plate} accessible accessibilityRole="header" accessibilityLabel={label}>
      <Image
        source={{ uri: logoUri }}
        style={{ height: HEIGHT, width: Math.min(HEIGHT * ratio, MAX_WIDTH) }}
        resizeMode="contain"
        onError={() => setBroken(logoUri)}
      />
    </View>
  );
}

const styles = StyleSheet.create({
  name: { fontSize: 17, fontWeight: "700" },
  plate: { backgroundColor: "#ffffff", borderRadius: 8, paddingHorizontal: 8, paddingVertical: 3 },
});
