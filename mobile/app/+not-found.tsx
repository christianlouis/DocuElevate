/** Redirect unmatched routes without interpreting URL text as a file path. */

import { Redirect } from "expo-router";
import React from "react";

/**
 * Declarative redirect: an imperative `router.replace()` inside an effect can
 * run before the root navigator is mounted on a cold start, which throws
 * "Attempted to navigate before mounting the Root Layout component" and
 * aborts a release build.
 */
export default function NotFoundScreen() {
  return <Redirect href="/" />;
}
