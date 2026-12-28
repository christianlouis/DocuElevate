/**
 * Which subfolders of a phone folder are uploaded.
 *
 * Documents directly in the picked folder always count. For subfolders there is
 * one general answer, which also covers folders created later, and exceptions
 * for single folders. An exception applies to everything below it until a deeper
 * exception says otherwise. The native scan follows the same logic
 * (modules/docuelevate-folder/ios/SubfolderRules.swift).
 */

export type FolderRules = {
  /** The general answer for every subfolder without an exception. */
  subfolders: boolean;
  /** Exceptions by path relative to the picked folder. */
  overrides: Record<string, boolean>;
};

/** Folders picked before subfolders could be chosen, and the preselection for new ones. */
export const ALL_SUBFOLDERS: FolderRules = { subfolders: true, overrides: {} };

/** The folder a path lies in; "" is the picked folder. */
export function parentPath(path: string): string {
  return path.slice(0, Math.max(0, path.lastIndexOf("/")));
}

/** Whether documents directly in `folder` are uploaded. */
export function isIncluded(rules: FolderRules | undefined, folder: string): boolean {
  if (!rules || folder === "") return true;
  for (let path = folder; path !== ""; path = parentPath(path)) {
    // hasOwn: a folder may be called "constructor".
    if (Object.hasOwn(rules.overrides, path)) return rules.overrides[path];
  }
  return rules.subfolders;
}

/** Something below `folder` is handled differently from the folder itself. */
export function isMixed(rules: FolderRules, folder: string): boolean {
  const own = isIncluded(rules, folder);
  return Object.entries(rules.overrides).some(([path, included]) => path.startsWith(`${folder}/`) && included !== own);
}

/** Tick or untick a folder together with everything below it. */
export function setIncluded(rules: FolderRules, folder: string, included: boolean): FolderRules {
  const overrides = Object.fromEntries(
    Object.entries(rules.overrides).filter(([path]) => path !== folder && !path.startsWith(`${folder}/`))
  );
  const next = { ...rules, overrides };
  // Only what differs from the folder above is an exception.
  return isIncluded(next, folder) === included ? next : { ...rules, overrides: { ...overrides, [folder]: included } };
}

/** The folders that differ from the general answer, for the line on the card. */
export function exceptions(rules: FolderRules): string[] {
  return Object.keys(rules.overrides)
    .filter((path) => rules.overrides[path] !== rules.subfolders)
    .sort((a, b) => a.localeCompare(b));
}

export function sameRules(a: FolderRules, b: FolderRules): boolean {
  const paths = Object.keys(a.overrides);
  return (
    a.subfolders === b.subfolders &&
    paths.length === Object.keys(b.overrides).length &&
    paths.every((path) => Object.hasOwn(b.overrides, path) && a.overrides[path] === b.overrides[path])
  );
}

/** The rules in the form the native scan takes. */
export function nativeRules(rules: FolderRules = ALL_SUBFOLDERS): {
  subfolders: boolean;
  included: string[];
  excluded: string[];
} {
  const paths = Object.keys(rules.overrides);
  return {
    subfolders: rules.subfolders,
    included: paths.filter((path) => rules.overrides[path]),
    excluded: paths.filter((path) => !rules.overrides[path]),
  };
}
