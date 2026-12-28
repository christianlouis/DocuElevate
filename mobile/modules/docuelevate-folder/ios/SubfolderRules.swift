import Foundation

/// Which subfolders of a picked folder are read. The nearest rule above a file decides; files that lie directly in
/// the picked folder are always read. Same logic as `isIncluded` in src/services/subfolders.ts.
struct SubfolderRules {
  /// Applies to every subfolder without a rule of its own, also to ones created later.
  let all: Bool
  /// Paths relative to the picked folder.
  let overrides: [String: Bool]

  init(all: Bool, included: [String], excluded: [String]) {
    self.all = all
    var overrides: [String: Bool] = [:]
    for path in included { overrides[path] = true }
    for path in excluded { overrides[path] = false }
    self.overrides = overrides
  }

  /// Whether files directly in `folder` are read ("" is the picked folder itself).
  func includes(_ folder: String) -> Bool {
    if folder.isEmpty { return true }
    var path = folder
    while !path.isEmpty {
      if let rule = overrides[path] { return rule }
      path = SubfolderRules.parent(of: path)
    }
    return all
  }

  /// Whether a scan has to look into `folder`: it is read itself, or something deeper in it is.
  func reaches(_ folder: String) -> Bool {
    includes(folder) || overrides.contains { path, included in included && path.hasPrefix(folder + "/") }
  }

  static func parent(of path: String) -> String {
    guard let slash = path.lastIndex(of: "/") else { return "" }
    return String(path[..<slash])
  }
}
