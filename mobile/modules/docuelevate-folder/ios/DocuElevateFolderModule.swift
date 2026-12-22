import CryptoKit
import ExpoModulesCore
import Foundation
import UIKit
import UniformTypeIdentifiers

/// Document types a folder scan picks up. Everything else in the folder is ignored.
private let allowedExtensions: Set<String> = [
  "pdf", "png", "jpg", "jpeg", "heic", "heif", "tif", "tiff", "gif", "webp", "bmp",
  "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "rtf", "txt", "eml", "msg",
]
/// Upper bound for one scan, so a huge folder cannot stall the app.
private let maxEntries = 5000
private let copyPrefix = "folder-source-"
/// Expo runs async functions of all modules on one serial queue. Reading a big or iCloud folder there blocks
/// everything else in the app, uploads included, so file work gets its own concurrent queue.
private let fileQueue = DispatchQueue(
  label: "org.docuelevate.folder-source", qos: .userInitiated, attributes: .concurrent
)
/// Seconds between two progress reports of a scan.
private let reportInterval: TimeInterval = 0.5

/// Phone folders as sources (#1520). The app keeps access through one security-scoped bookmark per folder and only reads:
/// files in the folder are never moved, changed or deleted.
public class DocuElevateFolderModule: Module {
  private var pickerDelegate: FolderPickerDelegate?

  public func definition() -> ModuleDefinition {
    Name("DocuElevateFolder")

    Events("scanProgress")

    AsyncFunction("pickFolder") { (key: String, promise: Promise) in
      guard let presenter = self.appContext?.utilities?.currentViewController() else {
        promise.reject("E_NO_VIEW", "The folder picker cannot be shown right now.")
        return
      }
      let picker = UIDocumentPickerViewController(forOpeningContentTypes: [UTType.folder], asCopy: false)
      picker.allowsMultipleSelection = false
      let delegate = FolderPickerDelegate { url in
        self.pickerDelegate = nil
        guard let url = url else {
          promise.resolve(nil)
          return
        }
        do {
          promise.resolve(try FolderStore.save(url: url, key: key))
        } catch {
          promise.reject("E_BOOKMARK", "The folder could not be remembered.")
        }
      }
      self.pickerDelegate = delegate
      picker.delegate = delegate
      presenter.present(picker, animated: true)
    }.runOnQueue(.main)

    AsyncFunction("getFolder") { (key: String) -> String? in
      guard let url = try? FolderStore.resolve(key: key) else { return nil }
      return url.lastPathComponent
    }

    AsyncFunction("clearFolder") { (key: String) in
      FolderStore.clear(key: key)
    }

    // `otherKeys` are the account's other folders: where one lies inside this one, it is left to its own scan.
    AsyncFunction("scanFolder") { (key: String, otherKeys: [String]) throws -> [[String: Any]] in
      guard let root = try FolderStore.resolve(key: key) else { throw FolderError.noFolder }
      let others = otherKeys.compactMap { other in (try? FolderStore.resolve(key: other))?.standardizedFileURL.path }
      return try FolderStore.withAccess(root) {
        try scan(root: root, excluding: Set(others)) { visited, found in
          // The folder was removed while it was being read.
          guard FolderStore.exists(key: key) else { throw FolderError.noFolder }
          self.sendEvent("scanProgress", ["key": key, "visited": visited, "found": found])
        }
      }
    }.runOnQueue(fileQueue)

    AsyncFunction("hashFile") { (key: String, relativePath: String) throws -> String in
      guard let root = try FolderStore.resolve(key: key) else { throw FolderError.noFolder }
      return try FolderStore.withAccess(root) { try sha256(of: try inside(root: root, relativePath: relativePath)) }
    }.runOnQueue(fileQueue)

    AsyncFunction("copyFile") { (key: String, relativePath: String) throws -> String in
      guard let root = try FolderStore.resolve(key: key) else { throw FolderError.noFolder }
      return try FolderStore.withAccess(root) {
        let source = try inside(root: root, relativePath: relativePath)
        let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
        let folder = caches.appendingPathComponent(copyPrefix + UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let target = folder.appendingPathComponent(source.lastPathComponent)
        try FileManager.default.copyItem(at: source, to: target)
        return target.absoluteString
      }
    }.runOnQueue(fileQueue)

    AsyncFunction("discardCopy") { (uri: String) in
      guard let url = URL(string: uri), url.isFileURL else { return }
      let folder = url.deletingLastPathComponent()
      let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0].standardizedFileURL.path
      guard folder.lastPathComponent.hasPrefix(copyPrefix),
            folder.standardizedFileURL.path.hasPrefix(caches + "/") else { return }
      try? FileManager.default.removeItem(at: folder)
    }
  }
}

private enum FolderError: Error { case noFolder, outsideFolder }

private enum FolderStore {
  static func defaultsKey(_ key: String) -> String { "org.docuelevate.folder-source." + key }

  static func save(url: URL, key: String) throws -> String {
    try withAccess(url) {
      let data = try url.bookmarkData(options: [], includingResourceValuesForKeys: nil, relativeTo: nil)
      UserDefaults.standard.set(data, forKey: defaultsKey(key))
    }
    return url.lastPathComponent
  }

  static func resolve(key: String) throws -> URL? {
    guard let data = UserDefaults.standard.data(forKey: defaultsKey(key)) else { return nil }
    var stale = false
    let url = try URL(resolvingBookmarkData: data, options: [], relativeTo: nil, bookmarkDataIsStale: &stale)
    if stale { _ = try? save(url: url, key: key) }
    return url
  }

  static func exists(key: String) -> Bool {
    UserDefaults.standard.data(forKey: defaultsKey(key)) != nil
  }

  static func clear(key: String) {
    UserDefaults.standard.removeObject(forKey: defaultsKey(key))
  }

  static func withAccess<T>(_ url: URL, _ body: () throws -> T) throws -> T {
    let accessing = url.startAccessingSecurityScopedResource()
    defer { if accessing { url.stopAccessingSecurityScopedResource() } }
    return try body()
  }
}

/// The file at `relativePath`, refusing anything that resolves outside the picked folder.
private func inside(root: URL, relativePath: String) throws -> URL {
  let base = root.standardizedFileURL.path
  let url = root.appendingPathComponent(relativePath).standardizedFileURL
  guard url.path.hasPrefix(base + "/") else { throw FolderError.outsideFolder }
  return url
}

private func scan(
  root: URL, excluding others: Set<String>, report: (_ visited: Int, _ found: Int) throws -> Void
) throws -> [[String: Any]] {
  let keys: [URLResourceKey] = [
    .isRegularFileKey, .fileSizeKey, .contentModificationDateKey, .ubiquitousItemDownloadingStatusKey,
  ]
  guard let enumerator = FileManager.default.enumerator(
    at: root, includingPropertiesForKeys: keys, options: [.skipsHiddenFiles, .skipsPackageDescendants]
  ) else { return [] }
  let base = root.standardizedFileURL.path
  var entries: [[String: Any]] = []
  var visited = 0
  var lastReport = Date()
  for case let url as URL in enumerator {
    if entries.count >= maxEntries { break }
    visited += 1
    if Date().timeIntervalSince(lastReport) >= reportInterval {
      lastReport = Date()
      try report(visited, entries.count)
    }
    if !others.isEmpty, others.contains(url.standardizedFileURL.path) {
      enumerator.skipDescendants()
      continue
    }
    guard allowedExtensions.contains(url.pathExtension.lowercased()) else { continue }
    guard let values = try? url.resourceValues(forKeys: Set(keys)), values.isRegularFile == true else { continue }
    let path = url.standardizedFileURL.path
    guard path.hasPrefix(base + "/") else { continue }
    entries.append([
      "path": String(path.dropFirst(base.count + 1)),
      "name": url.lastPathComponent,
      "size": values.fileSize ?? 0,
      "modified": (values.contentModificationDate?.timeIntervalSince1970 ?? 0) * 1000,
      "cloud": values.ubiquitousItemDownloadingStatus == .notDownloaded,
    ])
  }
  return entries
}

private func sha256(of url: URL) throws -> String {
  let handle = try FileHandle(forReadingFrom: url)
  defer { try? handle.close() }
  var hasher = SHA256()
  while let chunk = try handle.read(upToCount: 1 << 20), !chunk.isEmpty {
    hasher.update(data: chunk)
  }
  return hasher.finalize().map { String(format: "%02x", $0) }.joined()
}

private final class FolderPickerDelegate: NSObject, UIDocumentPickerDelegate {
  private let done: (URL?) -> Void

  init(done: @escaping (URL?) -> Void) {
    self.done = done
  }

  func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) {
    done(urls.first)
  }

  func documentPickerWasCancelled(_ controller: UIDocumentPickerViewController) {
    done(nil)
  }
}
