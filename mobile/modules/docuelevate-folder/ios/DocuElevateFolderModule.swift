import BackgroundTasks
import CryptoKit
import ExpoModulesCore
import Foundation
import UIKit
import UniformTypeIdentifiers

/// Document types a folder scan picks up. Everything else in the folder is ignored.
private let allowedExtensions: Set<String> = [
  "pdf", "png", "jpg", "jpeg", "heic", "heif", "tif", "tiff", "gif", "webp", "bmp",
  "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "rtf", "txt",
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
    // `included` and `excluded` are the subfolders that differ from `subfolders`, see SubfolderRules.
    AsyncFunction("scanFolder") { (
      key: String, scanId: String, otherKeys: [String], subfolders: Bool, included: [String], excluded: [String]
    ) throws -> [[String: Any]] in
      defer { CancelledScans.shared.remove(scanId) }
      guard let root = try FolderStore.resolve(key: key) else { throw FolderError.noFolder }
      let rules = SubfolderRules(all: subfolders, included: included, excluded: excluded)
      return try FolderStore.withAccess(root) {
        try scan(root: root, excluding: FolderStore.paths(of: otherKeys), rules: rules) { visited, found in
          // The folder was removed, or its subfolders were chosen anew, while it was being read.
          guard FolderStore.exists(key: key) else { throw FolderError.noFolder }
          guard !CancelledScans.shared.contains(scanId) else { throw FolderError.cancelled }
          self.sendEvent("scanProgress", ["key": key, "visited": visited, "found": found])
        }
      }
    }.runOnQueue(fileQueue)

    AsyncFunction("cancelScan") { (scanId: String) in
      CancelledScans.shared.insert(scanId)
    }

    // The folders directly in `relativePath` ("" is the picked folder), for choosing which ones are read.
    AsyncFunction("listSubfolders") { (
      key: String, relativePath: String, otherKeys: [String]
    ) throws -> [[String: Any]] in
      guard let root = try FolderStore.resolve(key: key) else { throw FolderError.noFolder }
      return try FolderStore.withAccess(root) {
        try subfolders(root: root, relativePath: relativePath, separate: FolderStore.paths(of: otherKeys))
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

    AsyncFunction("beginBackgroundRun") { (title: String, subtitle: String, visible: Bool) in
      MainActor.assumeIsolated { BackgroundRun.shared.begin(title: title, subtitle: subtitle, visible: visible) }
    }.runOnQueue(.main)

    AsyncFunction("updateBackgroundRun") { (work: Double, total: Double, subtitle: String) in
      MainActor.assumeIsolated { BackgroundRun.shared.update(work: work, total: total, subtitle: subtitle) }
    }.runOnQueue(.main)

    AsyncFunction("endBackgroundRun") {
      MainActor.assumeIsolated { BackgroundRun.shared.end() }
    }.runOnQueue(.main)
  }
}

/// Keeps the app running after the user leaves it, so uploads that are under way go on.
///
/// Every run gets the short time iOS grants any app (about half a minute). A visible run on iOS 26 and later also
/// becomes a continued processing task: iOS shows it with its progress, lets the user stop it, and lets the app go on
/// for as long as there is progress and the system has room. The uploads themselves run in JavaScript; this class only
/// asks for time. When iOS takes the time away, the app is paused and the uploads go on the next time it runs.
@MainActor
private final class BackgroundRun {
  static let shared = BackgroundRun()

  /// Also listed under BGTaskSchedulerPermittedIdentifiers in app.json.
  private let identifier = "org.docuelevate.mobile.folder-upload"
  /// Steps per file, so progress also moves while one large file is sent.
  private let stepsPerFile = 100.0

  private var active = false
  private var registered = false
  private var requested = false
  private var shortTime: UIBackgroundTaskIdentifier = .invalid
  private var task: BGTask?
  private var title = ""
  private var subtitle = ""
  private var completedSteps: Int64 = 0
  private var totalSteps: Int64 = 1

  /// Safe to call again while a run is active: it asks anew for whatever iOS has ended meanwhile.
  func begin(title: String, subtitle: String, visible: Bool) {
    active = true
    self.title = title
    self.subtitle = subtitle
    if shortTime == .invalid {
      shortTime = UIApplication.shared.beginBackgroundTask(withName: "folder-upload") {
        MainActor.assumeIsolated { BackgroundRun.shared.endShortTime() }
      }
    }
    if #available(iOS 26.0, *), visible, task == nil, !requested {
      requestContinuedTask()
    }
  }

  func update(work: Double, total: Double, subtitle: String) {
    guard active else { return }
    self.subtitle = subtitle
    totalSteps = max(1, Int64(total * stepsPerFile))
    completedSteps = min(totalSteps, max(0, Int64(work * stepsPerFile)))
    showProgress()
  }

  func end() {
    active = false
    if requested, task == nil {
      BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: identifier)
    }
    requested = false
    task?.setTaskCompleted(success: true)
    task = nil
    completedSteps = 0
    totalSteps = 1
    endShortTime()
  }

  private func endShortTime() {
    guard shortTime != .invalid else { return }
    let ending = shortTime
    shortTime = .invalid
    UIApplication.shared.endBackgroundTask(ending)
  }

  @available(iOS 26.0, *)
  private func requestContinuedTask() {
    if !registered {
      // Unlike other background tasks, a continued one may be registered after launch, but only once.
      registered = BGTaskScheduler.shared.register(forTaskWithIdentifier: identifier, using: .main) { task in
        MainActor.assumeIsolated { BackgroundRun.shared.started(task) }
      }
    }
    guard registered else { return }
    let request = BGContinuedProcessingTaskRequest(identifier: identifier, title: title, subtitle: subtitle)
    do {
      try BGTaskScheduler.shared.submit(request)
      requested = true
    } catch {
      // Refused, for example because background activity is switched off: the short time has to do.
      requested = false
    }
  }

  private func started(_ task: BGTask) {
    requested = false
    guard active else {
      task.setTaskCompleted(success: true)
      return
    }
    self.task = task
    task.expirationHandler = {
      DispatchQueue.main.async {
        MainActor.assumeIsolated { BackgroundRun.shared.expired() }
      }
    }
    showProgress()
  }

  private func expired() {
    task?.setTaskCompleted(success: false)
    task = nil
  }

  private func showProgress() {
    guard #available(iOS 26.0, *), let continued = task as? BGContinuedProcessingTask else { return }
    continued.progress.totalUnitCount = totalSteps
    continued.progress.completedUnitCount = completedSteps
    continued.updateTitle(title, subtitle: subtitle)
  }
}

private enum FolderError: Error { case noFolder, outsideFolder, cancelled }

/// Scans the app no longer wants. Scans run on another queue than the call that stops them.
private final class CancelledScans: @unchecked Sendable {
  static let shared = CancelledScans()

  private let lock = NSLock()
  private var ids: Set<String> = []

  func insert(_ id: String) { lock.withLock { _ = ids.insert(id) } }
  func remove(_ id: String) { lock.withLock { _ = ids.remove(id) } }
  func contains(_ id: String) -> Bool { lock.withLock { ids.contains(id) } }
}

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

  /// Where the folders behind `keys` lie; folders that are gone are left out.
  static func paths(of keys: [String]) -> Set<String> {
    Set(keys.compactMap { key in (try? resolve(key: key))?.standardizedFileURL.path })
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

/// The visible folders directly in `relativePath`, sorted like in the Files app. `separate` are folders the user added
/// on their own.
private func subfolders(root: URL, relativePath: String, separate: Set<String>) throws -> [[String: Any]] {
  let folder = relativePath.isEmpty ? root : try inside(root: root, relativePath: relativePath)
  let base = root.standardizedFileURL.path
  let keys: Set<URLResourceKey> = [.isDirectoryKey, .isPackageKey]
  return try FileManager.default
    .contentsOfDirectory(at: folder, includingPropertiesForKeys: Array(keys), options: [.skipsHiddenFiles])
    .filter { url in
      guard let values = try? url.resourceValues(forKeys: keys) else { return false }
      return values.isDirectory == true && values.isPackage != true
    }
    .sorted { $0.lastPathComponent.localizedStandardCompare($1.lastPathComponent) == .orderedAscending }
    .compactMap { url -> [String: Any]? in
      let path = url.standardizedFileURL.path
      guard path.hasPrefix(base + "/") else { return nil }
      return [
        "path": String(path.dropFirst(base.count + 1)),
        "name": url.lastPathComponent,
        "separate": separate.contains(path),
      ]
    }
}

private func scan(
  root: URL, excluding others: Set<String>, rules: SubfolderRules,
  report: (_ visited: Int, _ found: Int) throws -> Void
) throws -> [[String: Any]] {
  let keys: [URLResourceKey] = [
    .isDirectoryKey, .isRegularFileKey, .fileSizeKey, .contentModificationDateKey,
    .ubiquitousItemDownloadingStatusKey,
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
    let path = url.standardizedFileURL.path
    guard path.hasPrefix(base + "/") else { continue }
    let relative = String(path.dropFirst(base.count + 1))
    if (try? url.resourceValues(forKeys: [.isDirectoryKey]))?.isDirectory == true {
      if others.contains(path) || !rules.reaches(relative) { enumerator.skipDescendants() }
      continue
    }
    guard allowedExtensions.contains(url.pathExtension.lowercased()) else { continue }
    guard rules.includes(SubfolderRules.parent(of: relative)) else { continue }
    guard let values = try? url.resourceValues(forKeys: Set(keys)), values.isRegularFile == true else { continue }
    entries.append([
      "path": relative,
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
