import CoreText
import Security
import UIKit
import UniformTypeIdentifiers

private let keychainService = "org.docuelevate.share-auth"
private let maxItems = 10
private let maxItemBytes: Int64 = 50 * 1024 * 1024
private let maxTotalBytes: Int64 = 100 * 1024 * 1024
private func keychainGroup() -> String { Bundle.main.object(forInfoDictionaryKey: "DocuElevateKeychainAccessGroup") as? String ?? "org.docuelevate.shared" }
private struct Credential: Decodable, Equatable { let baseURL: String; let token: String; let ownerID: String }
private struct StagedFile { let index: Int; let url: URL; let name: String; let mime: String }
/// The Tribe the person works in. The upload names it, so it goes exactly where the label says.
private struct ChosenTribe { let id: String; let name: String; let personal: Bool }
private struct UploadFailure { let file: StagedFile; let message: String }
private struct StageError: Error { let message: String }
/// The extension cannot read the app's in-app language choice, so it follows the device language.
private var shareLanguage = (Locale.preferredLanguages.first ?? "en").lowercased().hasPrefix("de") ? "de" : "en"
private func tr(_ english: String, _ german: String) -> String { shareLanguage == "de" ? german : english }
/// DocuElevate blue (#1e40af), lightened (#60a5fa) in dark mode so it stays readable.
private let accent = UIColor { traits in
  traits.userInterfaceStyle == .dark
    ? UIColor(red: 96 / 255, green: 165 / 255, blue: 250 / 255, alpha: 1)
    : UIColor(red: 30 / 255, green: 64 / 255, blue: 175 / 255, alpha: 1)
}

final class ShareViewController: UIViewController, URLSessionTaskDelegate {
  private var staged = [StagedFile](), failures = [UploadFailure]()
  private var acceptedCredential: Credential?
  private var session: URLSession?, currentTask: URLSessionUploadTask?, currentBody: URL?
  private var cancelled = false
  private var tribe: ChosenTribe?, tribeAnswered = false, uploadWaits = false
  private let status = UILabel(), retry = UIButton(type: .system), cancel = UIButton(type: .system)
  private let spinner = UIActivityIndicatorView(style: .medium)
  private let titleLabel = UILabel(), serverLabel = UILabel(), tribeLabel = UILabel(), fileCard = UIView(), fileList = UIStackView()

  override func viewDidLoad() {
    #if DOCUELEVATE_SENTRY
    _ = startCrashReporting
    #endif
    super.viewDidLoad(); view.backgroundColor = .systemGroupedBackground; view.tintColor = accent

    let icon = UIImageView(image: UIImage(systemName: "folder.badge.gearshape", withConfiguration: UIImage.SymbolConfiguration(pointSize: 26, weight: .semibold)))
    icon.tintColor = .white; icon.translatesAutoresizingMaskIntoConstraints = false
    let badge = UIView(); badge.backgroundColor = accent; badge.layer.cornerRadius = 16; badge.layer.cornerCurve = .continuous
    badge.translatesAutoresizingMaskIntoConstraints = false; badge.addSubview(icon)

    titleLabel.text = tr("Send to DocuElevate", "An DocuElevate senden"); titleLabel.textAlignment = .center; titleLabel.numberOfLines = 0
    titleLabel.font = UIFont.systemFont(ofSize: UIFont.preferredFont(forTextStyle: .title2).pointSize, weight: .bold)
    serverLabel.font = .preferredFont(forTextStyle: .subheadline); serverLabel.adjustsFontForContentSizeCategory = true
    serverLabel.textColor = .secondaryLabel; serverLabel.textAlignment = .center; serverLabel.numberOfLines = 0
    serverLabel.text = readCredential().flatMap { secureURL($0.baseURL)?.host }
    serverLabel.isHidden = serverLabel.text == nil

    tribeLabel.font = .preferredFont(forTextStyle: .subheadline); tribeLabel.adjustsFontForContentSizeCategory = true
    tribeLabel.textAlignment = .center; tribeLabel.numberOfLines = 0; tribeLabel.isHidden = true

    fileCard.backgroundColor = .secondarySystemGroupedBackground; fileCard.layer.cornerRadius = 12; fileCard.layer.cornerCurve = .continuous
    fileCard.clipsToBounds = true; fileCard.isHidden = true
    fileList.axis = .vertical; fileList.translatesAutoresizingMaskIntoConstraints = false; fileCard.addSubview(fileList)

    status.numberOfLines = 0; status.textAlignment = .center; status.font = .preferredFont(forTextStyle: .footnote)
    status.adjustsFontForContentSizeCategory = true
    setStatus(tr("Preparing shared items…", "Dateien werden vorbereitet …")); spinner.startAnimating()

    style(retry, tr("Retry failed uploads", "Fehlgeschlagene erneut hochladen"), filled: true)
    style(cancel, tr("Cancel", "Abbrechen"), filled: false)
    retry.addTarget(self, action: #selector(retryFailed), for: .touchUpInside)
    cancel.addTarget(self, action: #selector(cancelShare), for: .touchUpInside)
    retry.isHidden = true

    let header = UIStackView(arrangedSubviews: [badge, titleLabel, serverLabel, tribeLabel]); header.axis = .vertical; header.alignment = .center; header.spacing = 4
    header.setCustomSpacing(16, after: badge)
    let content = UIStackView(arrangedSubviews: [header, fileCard, spinner, status]); content.axis = .vertical; content.spacing = 24
    content.translatesAutoresizingMaskIntoConstraints = false
    let scroll = UIScrollView(); scroll.alwaysBounceVertical = true; scroll.translatesAutoresizingMaskIntoConstraints = false; scroll.addSubview(content)
    let buttons = UIStackView(arrangedSubviews: [retry, cancel]); buttons.axis = .vertical; buttons.spacing = 8
    buttons.translatesAutoresizingMaskIntoConstraints = false
    view.addSubview(scroll); view.addSubview(buttons)
    NSLayoutConstraint.activate([
      badge.widthAnchor.constraint(equalToConstant: 64), badge.heightAnchor.constraint(equalToConstant: 64),
      icon.centerXAnchor.constraint(equalTo: badge.centerXAnchor), icon.centerYAnchor.constraint(equalTo: badge.centerYAnchor),
      fileList.topAnchor.constraint(equalTo: fileCard.topAnchor), fileList.bottomAnchor.constraint(equalTo: fileCard.bottomAnchor),
      fileList.leadingAnchor.constraint(equalTo: fileCard.leadingAnchor), fileList.trailingAnchor.constraint(equalTo: fileCard.trailingAnchor),
      scroll.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor),
      scroll.leadingAnchor.constraint(equalTo: view.leadingAnchor), scroll.trailingAnchor.constraint(equalTo: view.trailingAnchor),
      scroll.bottomAnchor.constraint(equalTo: buttons.topAnchor, constant: -12),
      content.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor, constant: 40),
      content.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor, constant: -20),
      content.leadingAnchor.constraint(equalTo: scroll.frameLayoutGuide.leadingAnchor, constant: 20),
      content.trailingAnchor.constraint(equalTo: scroll.frameLayoutGuide.trailingAnchor, constant: -20),
      buttons.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: 20),
      buttons.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -20),
      buttons.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -12),
    ])
    guard let credential = readCredential() else { fail(tr("Sign in to DocuElevate first, then share again.", "Bitte melde dich zuerst in der DocuElevate-App an und teile dann erneut.")); return }
    askForTribe(credential); stageItems()
  }

  @objc private func cancelShare() { cancelled = true; currentTask?.cancel(); session?.invalidateAndCancel(); removeCurrentBody(); cleanup(); extensionContext?.cancelRequest(withError: NSError(domain: "DocuElevate.Share", code: NSUserCancelledError)) }
  /// Asks which Tribe is chosen while the files are prepared. The upload waits for the answer, at most five seconds.
  /// Without one nothing is shown and the upload names no Tribe, so it stays in the personal space.
  private func askForTribe(_ credential: Credential) {
    guard let base = secureURL(credential.baseURL) else { tribeAnswered = true; return }
    var request = URLRequest(url: base.appendingPathComponent("api/tribes/active"), timeoutInterval: 5)
    request.httpShouldHandleCookies = false; request.setValue("Bearer \(credential.token)", forHTTPHeaderField: "Authorization")
    uploadSession().dataTask(with: request) { [weak self] data, response, _ in
      DispatchQueue.main.async {
        guard let self, !self.cancelled else { return }
        self.showTribe((response as? HTTPURLResponse)?.statusCode == 200 ? self.chosenTribe(data) : nil); self.tribeAnswered = true
        if self.uploadWaits { self.uploadWaits = false; self.startUpload() }
      }
    }.resume()
  }
  private func chosenTribe(_ data: Data?) -> ChosenTribe? {
    guard let data, let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any], let tribes = json["tribes"] as? [[String: Any]],
          let active = tribes.first(where: { $0["active"] as? Bool == true }), let id = active["tribe_id"] as? String, let name = active["name"] as? String else { return nil }
    return ChosenTribe(id: id, name: name, personal: active["personal"] as? Bool == true)
  }
  private func showTribe(_ chosen: ChosenTribe?) {
    tribe = chosen; tribeLabel.isHidden = chosen == nil
    tribeLabel.text = chosen.map { $0.personal ? tr("Stays with you: only you can see it.", "Bleibt bei dir: Nur du kannst es sehen.") : tr("Goes to \($0.name)", "Kommt zu \($0.name)") }
  }
  private func uploadSession() -> URLSession {
    if let session { return session }
    let created = URLSession(configuration: .ephemeral, delegate: self, delegateQueue: nil); session = created
    return created
  }
  private func startUpload() {
    guard tribeAnswered else { uploadWaits = true; spinner.startAnimating(); return }
    guard let credential = readCredential(), let base = secureURL(credential.baseURL) else { fail(tr("Your signed-in server is unavailable or is not an HTTPS URL.", "Der angemeldete Server ist nicht verfügbar oder keine HTTPS-Adresse.")); return }
    guard stagedBytes() <= maxTotalBytes else { fail(tr("Shared files exceed the 100 MB limit.", "Die geteilten Dateien sind zusammen größer als 100 MB.")); return }
    acceptedCredential = credential; failures = []; begin(files: staged, credential: credential, base: base)
  }
  @objc private func retryFailed() {
    let files = failures.map(\.file)
    guard let previous = acceptedCredential, let current = readCredential(), previous.baseURL == current.baseURL, previous.ownerID == current.ownerID, let base = secureURL(current.baseURL) else { fail(tr("Your signed-in server or account changed. Reopen sharing from the current session.", "Server oder Konto haben sich geändert. Bitte teile die Datei erneut.")); return }
    failures = []; begin(files: files, credential: current, base: base)
  }
  private func begin(files: [StagedFile], credential: Credential, base: URL) {
    guard !files.isEmpty else { fail(tr("No supported shared content was found.", "Es wurde kein unterstützter Inhalt gefunden.")); return }
    cancelled = false; retry.isHidden = true; cancel.isHidden = false; setStatus(nil)
    spinner.startAnimating(); uploadNext(files, 0, credential, base)
  }

  private func stageItems() {
    let providers = (extensionContext?.inputItems ?? []).compactMap { $0 as? NSExtensionItem }.flatMap { $0.attachments ?? [] }
    guard !providers.isEmpty else { fail(tr("No supported shared content was found.", "Es wurde kein unterstützter Inhalt gefunden.")); return }
    guard providers.count <= maxItems else { fail(tr("Select no more than \(maxItems) items.", "Bitte wähle höchstens \(maxItems) Dateien aus.")); return }
    let group = DispatchGroup(); var results = Array<Result<StagedFile, StageError>?>(repeating: nil, count: providers.count)
    for (index, provider) in providers.enumerated() { group.enter(); stage(provider, index) { result in DispatchQueue.main.async { if self.cancelled, case let .success(file) = result { try? FileManager.default.removeItem(at: file.url) } else { results[index] = result }; group.leave() } } }
    group.notify(queue: .main) {
      guard !self.cancelled else { return }
      let finished = results.compactMap { $0 }, errors = finished.compactMap { result -> String? in if case let .failure(error) = result { return error.message }; return nil }
      self.staged = finished.compactMap { try? $0.get() }.sorted { $0.index < $1.index }
      guard errors.isEmpty else { self.cleanup(); self.fail(errors.joined(separator: "\n")); return }
      guard !self.staged.isEmpty else { self.fail(tr("No supported shared content was found.", "Es wurde kein unterstützter Inhalt gefunden.")); return }
      guard self.stagedBytes() <= maxTotalBytes else { self.cleanup(); self.fail(tr("Shared files exceed the 100 MB limit.", "Die geteilten Dateien sind zusammen größer als 100 MB.")); return }
      self.showFiles(); self.startUpload()
    }
  }
  private func stage(_ provider: NSItemProvider, _ index: Int, _ completion: @escaping (Result<StagedFile, StageError>) -> Void) {
    let fileTypes = [UTType.pdf.identifier, "public.email-message", UTType.fileURL.identifier]
    if let type = fileTypes.first(where: provider.hasItemConformingToTypeIdentifier) {
      if type == UTType.fileURL.identifier {
        provider.loadObject(ofClass: NSURL.self) { object, error in
          let source = (object as? NSURL).map { $0 as URL }
          guard let source, error == nil else { completion(.failure(StageError(message: self.itemError(index, tr("could not be read", "konnte nicht gelesen werden"))))); return }
          self.stageFile(source, provider.suggestedName, index, completion)
        }
        return
      }
      provider.loadFileRepresentation(forTypeIdentifier: type) { source, error in
        guard let source, error == nil else { completion(.failure(StageError(message: self.itemError(index, tr("could not be read", "konnte nicht gelesen werden"))))); return }
        if source.pathExtension.lowercased() == "eml" || self.isRawEML(source, provider.suggestedName) { completion(.failure(self.rawEMLGuard(index))); return }
        do { let values = try source.resourceValues(forKeys: [.fileSizeKey, .nameKey]); guard let size = values.fileSize, Int64(size) <= maxItemBytes else { completion(.failure(StageError(message: self.itemError(index, tr("exceeds the 50 MB limit", "ist größer als 50 MB"))))); return }; let name = self.safeName(values.name ?? source.lastPathComponent); let dest = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + "-" + name); try FileManager.default.copyItem(at: source, to: dest); completion(.success(StagedFile(index: index, url: dest, name: name, mime: self.mime(source.pathExtension)))) } catch { completion(.failure(StageError(message: self.itemError(index, tr("could not be staged", "konnte nicht vorbereitet werden"))))) }
      }; return
    }
    if let type = [UTType.url.identifier, UTType.plainText.identifier].first(where: provider.hasItemConformingToTypeIdentifier) {
      provider.loadItem(forTypeIdentifier: type, options: nil) { item, error in
        guard error == nil else { completion(.failure(StageError(message: self.itemError(index, tr("could not be read", "konnte nicht gelesen werden"))))); return }
        do { completion(.success(try self.makePDF((item as? URL)?.absoluteString ?? (item as? String) ?? "", index))) } catch { completion(.failure(StageError(message: self.itemError(index, tr("could not be converted to a document", "konnte nicht in ein Dokument umgewandelt werden"))))) }
      }
      return
    }
    guard provider.hasItemConformingToTypeIdentifier(UTType.data.identifier) else { completion(.failure(StageError(message: itemError(index, tr("uses an unsupported format", "hat ein nicht unterstütztes Format"))))); return }
    provider.loadFileRepresentation(forTypeIdentifier: UTType.data.identifier) { source, error in
      guard let source, error == nil else { completion(.failure(StageError(message: self.itemError(index, tr("could not be read", "konnte nicht gelesen werden"))))); return }
      if source.pathExtension.lowercased() == "eml" || self.isRawEML(source, provider.suggestedName) { completion(.failure(self.rawEMLGuard(index))); return }
      do { let values = try source.resourceValues(forKeys: [.fileSizeKey, .nameKey]); guard let size = values.fileSize, Int64(size) <= maxItemBytes else { completion(.failure(StageError(message: self.itemError(index, tr("exceeds the 50 MB limit", "ist größer als 50 MB"))))); return }; let name = self.safeName(values.name ?? source.lastPathComponent); let dest = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + "-" + name); try FileManager.default.copyItem(at: source, to: dest); completion(.success(StagedFile(index: index, url: dest, name: name, mime: self.mime(source.pathExtension)))) } catch { completion(.failure(StageError(message: self.itemError(index, tr("could not be staged", "konnte nicht vorbereitet werden"))))) }
    }
  }
  private func stageFile(_ source: URL, _ suggestedName: String?, _ index: Int, _ completion: @escaping (Result<StagedFile, StageError>) -> Void) {
    if isRawEML(source, suggestedName) { completion(.failure(rawEMLGuard(index))); return }
    do { let values = try source.resourceValues(forKeys: [.fileSizeKey, .nameKey]); guard let size = values.fileSize, Int64(size) <= maxItemBytes else { completion(.failure(StageError(message: itemError(index, tr("exceeds the 50 MB limit", "ist größer als 50 MB"))))); return }; let name = safeName(values.name ?? source.lastPathComponent); let dest = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + "-" + name); try FileManager.default.copyItem(at: source, to: dest); completion(.success(StagedFile(index: index, url: dest, name: name, mime: mime(source.pathExtension)))) } catch { completion(.failure(StageError(message: itemError(index, tr("could not be staged", "konnte nicht vorbereitet werden"))))) }
  }
  private func makePDF(_ text: String, _ index: Int) throws -> StagedFile {
    guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw CocoaError(.fileWriteInvalidFileName) }
    let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + "-shared-text.pdf"), page = CGSize(width: 612, height: 792), margin: CGFloat = 40
    let style = NSMutableParagraphStyle(); style.lineBreakMode = .byWordWrapping
    let string = NSAttributedString(string: text, attributes: [.font: UIFont.systemFont(ofSize: 12), .paragraphStyle: style]), framesetter = CTFramesetterCreateWithAttributedString(string)
    var location = 0, couldNotAdvance = false
    try UIGraphicsPDFRenderer(bounds: CGRect(origin: .zero, size: page)).writePDF(to: url) { context in
      while location < string.length {
        context.beginPage(); let cg = context.cgContext; cg.saveGState(); cg.textMatrix = .identity; cg.translateBy(x: margin, y: page.height - margin); cg.scaleBy(x: 1, y: -1); let path = CGMutablePath(); path.addRect(CGRect(x: 0, y: 0, width: page.width - 2 * margin, height: page.height - 2 * margin)); let frame = CTFramesetterCreateFrame(framesetter, CFRange(location: location, length: 0), path, nil); CTFrameDraw(frame, cg); let length = CTFrameGetVisibleStringRange(frame).length; cg.restoreGState()
        guard length > 0 else { couldNotAdvance = true; break }
        location += length
      }
    }
    guard !couldNotAdvance else { try? FileManager.default.removeItem(at: url); throw CocoaError(.fileWriteUnknown) }
    return StagedFile(index: index, url: url, name: "shared-text-\(Int(Date().timeIntervalSince1970))-\(index + 1).pdf", mime: "application/pdf")
  }

  private func uploadNext(_ files: [StagedFile], _ index: Int, _ credential: Credential, _ base: URL) {
    guard !cancelled else { return }; guard index < files.count else { finish(); return }; showProgress(index + 1, files.count); let file = files[index], boundary = "DocuElevate-\(UUID().uuidString)", body = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".multipart")
    do { try multipart(file, boundary, body) } catch { failures.append(UploadFailure(file: file, message: itemError(file.index, tr("could not be prepared for upload", "konnte nicht für den Upload vorbereitet werden")))); uploadNext(files, index + 1, credential, base); return }
    var request = URLRequest(url: base.appendingPathComponent("api/ui-upload")); request.httpMethod = "POST"; request.httpShouldHandleCookies = false; request.setValue("Bearer \(credential.token)", forHTTPHeaderField: "Authorization"); request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type"); currentBody = body
    if let tribe { request.setValue(tribe.id, forHTTPHeaderField: "X-DocuElevate-Tribe") }
    currentTask = uploadSession().uploadTask(with: request, fromFile: body) { [weak self] data, response, error in DispatchQueue.main.async { guard let self else { return }; self.removeCurrentBody(); self.currentTask = nil; guard !self.cancelled else { return }; if !self.accepted(data, response, error) { self.failures.append(UploadFailure(file: file, message: self.itemError(file.index, self.failureMessage(response, error, data)))) }; self.uploadNext(files, index + 1, credential, base) } }
    currentTask?.resume()
  }
  private func finish() {
    spinner.stopAnimating()
    if failures.isEmpty {
      cleanup(); session?.finishTasksAndInvalidate(); cancel.isHidden = true
      setStatus(tr("✓ Uploaded and queued for processing.", "✓ Hochgeladen, die Verarbeitung läuft."))
      DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
        guard let self, !self.cancelled else { return }; self.extensionContext?.completeRequest(returningItems: nil)
      }
    } else {
      setStatus(failures.map(\.message).joined(separator: "\n"), error: true); retry.isHidden = false; cancel.isHidden = false
    }
  }
  private func accepted(_ data: Data?, _ response: URLResponse?, _ error: Error?) -> Bool { guard error == nil, let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode), let data, let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any], let status = json["status"] as? String else { return false }; if status == "queued" { return !(json["task_id"] as? String ?? "").isEmpty }; return status == "duplicate" && json["duplicate_of"] is [String: Any] }
  private func failureMessage(_ response: URLResponse?, _ error: Error?, _ data: Data? = nil) -> String {
    if error != nil { return tr("could not reach the server", "hat den Server nicht erreicht") }
    if let http = response as? HTTPURLResponse {
      let code = http.statusCode
      switch code {
      case 402:
        // The server says why in the person's language, for example that the plan has ended.
        guard let reason = serverReason(data) else { return tr("was not accepted because of your plan (HTTP 402)", "wurde wegen deines Tarifs nicht angenommen (HTTP 402)") }
        return tr("was not accepted: \(reason)", "wurde nicht angenommen: \(reason)")
      case 401, 403: return tr("was not accepted by the server (HTTP \(code)). Open the main DocuElevate app, sign in with upload permission, then retry.", "wurde vom Server abgelehnt (HTTP \(code)). Öffne die DocuElevate-App, melde dich mit Upload-Berechtigung an und versuche es erneut.")
      case 400, 415, 422: return tr("was rejected by the server (HTTP \(code)). Share a PDF or another supported document, then retry.", "wurde vom Server zurückgewiesen (HTTP \(code)). Teile ein PDF oder ein anderes unterstütztes Dokument und versuche es erneut.")
      default: return tr("was not accepted by the server (HTTP \(code))", "wurde vom Server nicht angenommen (HTTP \(code))")
      }
    }
    return tr("did not receive a valid server response", "erhielt keine gültige Antwort vom Server")
  }
  /// The server's explanation, without the final full stop that itemError adds.
  private func serverReason(_ data: Data?) -> String? {
    guard let data, let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any], let detail = json["detail"] as? String, !detail.isEmpty else { return nil }
    return detail.hasSuffix(".") ? String(detail.dropLast()) : detail
  }
  private func multipart(_ file: StagedFile, _ boundary: String, _ destination: URL) throws { FileManager.default.createFile(atPath: destination.path, contents: nil); let out = try FileHandle(forWritingTo: destination); defer { try? out.close() }; out.write(Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"\(file.name)\"\r\nContent-Type: \(file.mime)\r\n\r\n".utf8)); let input = try FileHandle(forReadingFrom: file.url); defer { try? input.close() }; while let chunk = try input.read(upToCount: 1024 * 1024), !chunk.isEmpty { out.write(chunk) }; out.write(Data("\r\n--\(boundary)--\r\n".utf8)) }
  func urlSession(_: URLSession, task _: URLSessionTask, willPerformHTTPRedirection _: HTTPURLResponse, newRequest _: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
  private func secureURL(_ value: String) -> URL? { guard let url = URL(string: value), url.scheme?.lowercased() == "https", url.host != nil else { return nil }; return url }
  private func readCredential() -> Credential? { let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: keychainService, kSecAttrAccount as String: keychainService, kSecAttrAccessGroup as String: keychainGroup(), kSecReturnData as String: true]; var result: CFTypeRef?; guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess, let data = result as? Data else { return nil }; return try? JSONDecoder().decode(Credential.self, from: data) }
  private func fileBytes(_ file: StagedFile) -> Int64 { Int64((try? file.url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0) }
  private func stagedBytes() -> Int64 { staged.reduce(0) { $0 + fileBytes($1) } }

  // MARK: - Presentation

  private func style(_ button: UIButton, _ title: String, filled: Bool) {
    var config: UIButton.Configuration = filled ? .filled() : .plain()
    config.title = title; config.buttonSize = .large; config.cornerStyle = .large
    config.baseBackgroundColor = filled ? accent : nil; config.baseForegroundColor = filled ? .white : accent
    button.configuration = config
  }
  private func setStatus(_ text: String?, error: Bool = false) {
    status.text = text; status.isHidden = text == nil; status.textColor = error ? .systemRed : .secondaryLabel
  }
  private func showProgress(_ current: Int, _ total: Int) {
    setStatus(total == 1 ? tr("Uploading…", "Wird hochgeladen …") : tr("Uploading \(current) of \(total)…", "Wird hochgeladen … \(current) von \(total)"))
  }
  private func showFiles() {
    spinner.stopAnimating(); setStatus(nil)
    fileList.arrangedSubviews.forEach { $0.removeFromSuperview() }
    for (offset, file) in staged.enumerated() {
      if offset > 0 {
        let line = UIView(); line.backgroundColor = .separator
        line.heightAnchor.constraint(equalToConstant: 1 / max(traitCollection.displayScale, 1)).isActive = true
        fileList.addArrangedSubview(line)
      }
      fileList.addArrangedSubview(fileRow(file))
    }
    fileCard.isHidden = staged.isEmpty
  }
  private func fileRow(_ file: StagedFile) -> UIView {
    let icon = UIImageView(image: UIImage(systemName: file.mime == "application/pdf" ? "doc.richtext" : "doc"))
    icon.tintColor = accent; icon.contentMode = .scaleAspectFit; icon.translatesAutoresizingMaskIntoConstraints = false
    let name = UILabel(); name.text = file.name; name.font = .preferredFont(forTextStyle: .body); name.adjustsFontForContentSizeCategory = true
    name.lineBreakMode = .byTruncatingMiddle
    let size = UILabel(); size.text = ByteCountFormatter.string(fromByteCount: fileBytes(file), countStyle: .file)
    size.font = .preferredFont(forTextStyle: .footnote); size.adjustsFontForContentSizeCategory = true; size.textColor = .secondaryLabel
    let text = UIStackView(arrangedSubviews: [name, size]); text.axis = .vertical; text.spacing = 2
    let row = UIStackView(arrangedSubviews: [icon, text]); row.spacing = 12; row.alignment = .center
    row.isLayoutMarginsRelativeArrangement = true; row.directionalLayoutMargins = NSDirectionalEdgeInsets(top: 12, leading: 16, bottom: 12, trailing: 16)
    NSLayoutConstraint.activate([icon.widthAnchor.constraint(equalToConstant: 28), icon.heightAnchor.constraint(equalToConstant: 28)])
    return row
  }
  private func cleanup() { Set(staged.map { $0.url.path }).forEach { try? FileManager.default.removeItem(atPath: $0) }; staged = []; failures = [] }
  private func removeCurrentBody() { if let currentBody { try? FileManager.default.removeItem(at: currentBody) }; currentBody = nil }
  private func fail(_ message: String) {
    spinner.stopAnimating(); retry.isHidden = true; fileCard.isHidden = staged.isEmpty
    setStatus(message, error: true); style(cancel, tr("Close", "Schließen"), filled: false)
  }
  private func itemError(_ index: Int, _ message: String) -> String { tr("Item \(index + 1) \(message).", "Datei \(index + 1) \(message).") }
  private func isRawEML(_ source: URL, _ suggestedName: String?) -> Bool { source.pathExtension.lowercased() == "eml" || suggestedName?.split(separator: ".").last?.lowercased() == "eml" }
  private func rawEMLGuard(_ index: Int) -> StageError { StageError(message: itemError(index, tr("raw .eml files are not supported; share the mail text or a PDF attachment, or print the mail as PDF, then retry", "ist eine .eml-Datei, die nicht unterstützt wird. Teile den Mailtext oder einen PDF-Anhang oder drucke die Mail als PDF und versuche es erneut"))) }
  private func safeName(_ value: String) -> String { let clean = value.replacingOccurrences(of: "[^A-Za-z0-9._-]", with: "_", options: .regularExpression); return clean.isEmpty ? "shared-document" : String(clean.prefix(120)) }
  private func mime(_ ext: String) -> String { UTType(filenameExtension: ext)?.preferredMIMEType ?? "application/octet-stream" }
}

#if SHARE_EXTENSION_HARNESS
import PDFKit

private final class HarnessURLProtocol: URLProtocol {
  struct Reply { let status: Int; let data: Data; let hold: Bool }
  private static let lock = NSLock()
  private static var replies = [Reply](), recordedRequests = 0, stoppedRequests = 0
  private var stopped = false

  static func configure(_ values: [Reply]) { lock.lock(); replies = values; recordedRequests = 0; stoppedRequests = 0; lock.unlock() }
  static var requestCount: Int { lock.lock(); defer { lock.unlock() }; return recordedRequests }
  static var stopCount: Int { lock.lock(); defer { lock.unlock() }; return stoppedRequests }
  override class func canInit(with request: URLRequest) -> Bool { request.url?.host == "example.invalid" }
  override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
  override func startLoading() {
    Self.lock.lock(); Self.recordedRequests += 1; let reply = Self.replies.removeFirst(); Self.lock.unlock()
    guard !reply.hold else { return }
    DispatchQueue.global().async { [weak self] in
      guard let self, !self.stopped, let url = self.request.url else { return }
      let response = HTTPURLResponse(url: url, statusCode: reply.status, httpVersion: nil, headerFields: nil)!
      self.client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
      self.client?.urlProtocol(self, didLoad: reply.data)
      self.client?.urlProtocolDidFinishLoading(self)
    }
  }
  override func stopLoading() { Self.lock.lock(); stopped = true; Self.stoppedRequests += 1; Self.lock.unlock() }
}

private extension ShareViewController {
  func waitForHarness(_ condition: @escaping () -> Bool, timeout: TimeInterval = 3) -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while !condition(), Date() < deadline { RunLoop.current.run(until: Date().addingTimeInterval(0.01)) }
    return condition()
  }
  func harnessSession() -> URLSession {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [HarnessURLProtocol.self]
    return URLSession(configuration: configuration, delegate: self, delegateQueue: nil)
  }
  func runHarness() throws {
    shareLanguage = "en"
    let tail = "TAIL-DO-NOT-CLIP"
    let longText = (0..<80).map { "Paragraph \($0): " + String(repeating: "wrapped words ", count: 20) }.joined(separator: "\n\n") + "\n" + String(repeating: "x", count: 192) + "\n" + tail
    let rendered = try makePDF(longText, 0)
    defer { try? FileManager.default.removeItem(at: rendered.url) }
    guard let document = PDFDocument(url: rendered.url), document.pageCount > 1,
          (0..<document.pageCount).compactMap({ document.page(at: $0)?.string }).joined().contains(tail) else { fatalError("PDF pagination lost wrapped content") }

    let input = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".pdf")
    try Data([0x25, 0x50, 0x44, 0x46]).write(to: input)
    defer { try? FileManager.default.removeItem(at: input) }
    let body = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".multipart")
    defer { try? FileManager.default.removeItem(at: body) }
    try multipart(StagedFile(index: 0, url: input, name: "sample.pdf", mime: "application/pdf"), "HarnessBoundary", body)
    let multipart = try Data(contentsOf: body)
    guard String(data: multipart, encoding: .utf8)?.contains("--HarnessBoundary\r\nContent-Disposition: form-data; name=\"file\"; filename=\"sample.pdf\"") == true,
          String(data: multipart, encoding: .utf8)?.hasSuffix("\r\n--HarnessBoundary--\r\n") == true else { fatalError("multipart framing is invalid") }

    let queued = try JSONSerialization.data(withJSONObject: ["status": "queued", "task_id": "harness-task"])
    let duplicate = try JSONSerialization.data(withJSONObject: ["status": "duplicate", "duplicate_of": ["id": 1]])
    let missingTask = try JSONSerialization.data(withJSONObject: ["status": "queued"])
    let response = HTTPURLResponse(url: URL(string: "https://example.invalid/api/ui-upload")!, statusCode: 200, httpVersion: nil, headerFields: nil)!
    guard accepted(queued, response, nil), accepted(duplicate, response, nil), !accepted(missingTask, response, nil) else { fatalError("upload receipt validation is invalid") }
    for status in [401, 403] {
      let response = HTTPURLResponse(url: URL(string: "https://example.invalid/api/ui-upload")!, statusCode: status, httpVersion: nil, headerFields: nil)!
      let message = failureMessage(response, nil)
      guard message.contains("Open the main DocuElevate app"), message.contains("upload permission"), message.contains("retry") else { fatalError("HTTP \(status) guidance is not actionable") }
    }
    for status in [400, 415, 422] {
      let response = HTTPURLResponse(url: URL(string: "https://example.invalid/api/ui-upload")!, statusCode: status, httpVersion: nil, headerFields: nil)!
      let message = failureMessage(response, nil)
      guard message.contains("PDF"), message.contains("supported document") else { fatalError("HTTP \(status) rejection guidance is incomplete") }
    }
    let paymentRequired = HTTPURLResponse(url: URL(string: "https://example.invalid/api/ui-upload")!, statusCode: 402, httpVersion: nil, headerFields: nil)!
    let planEnded = try JSONSerialization.data(withJSONObject: ["detail": "Your Tribe has no active plan."])
    guard itemError(0, failureMessage(paymentRequired, nil, planEnded)) == "Item 1 was not accepted: Your Tribe has no active plan.",
          failureMessage(paymentRequired, nil, nil).contains("HTTP 402") else { fatalError("HTTP 402 does not show the reason of the server") }
    let choice = try JSONSerialization.data(withJSONObject: ["tribes": [["tribe_id": "fam", "name": "Fam", "active": true, "personal": false], ["tribe_id": "own", "name": "Own", "active": false, "personal": true]]])
    let noChoice = try JSONSerialization.data(withJSONObject: ["tribes": [["tribe_id": "fam", "name": "Fam", "active": false, "personal": false]]])
    guard chosenTribe(choice)?.id == "fam", chosenTribe(noChoice) == nil, chosenTribe(nil) == nil else { fatalError("the chosen Tribe is not read correctly") }
    showTribe(chosenTribe(choice))
    guard tribeLabel.text == "Goes to Fam", !tribeLabel.isHidden else { fatalError("the chosen Tribe is not shown") }
    showTribe(nil)
    guard tribeLabel.isHidden else { fatalError("All Tribes must show nothing") }
    let rawEMLMessage = rawEMLGuard(0).message
    guard rawEMLMessage.contains("raw .eml files"), rawEMLMessage.contains("mail text"), rawEMLMessage.contains("PDF attachment"), rawEMLMessage.contains("print the mail as PDF") else { fatalError("raw .eml guidance is incomplete") }
    guard isRawEML(URL(fileURLWithPath: "/tmp/file_URL"), "message.eml"), isRawEML(URL(fileURLWithPath: "/tmp/message.eml"), nil), !isRawEML(URL(fileURLWithPath: "/tmp/file_URL"), "message.pdf") else { fatalError("raw .eml source-name guard is invalid") }
    let emlFixture = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".eml")
    try Data("From: harness@example.invalid\r\n\r\nMail body".utf8).write(to: emlFixture)
    defer { try? FileManager.default.removeItem(at: emlFixture) }
    guard let emlProvider = NSItemProvider(contentsOf: emlFixture) else { fatalError("could not create EML item provider") }
    var emlResult: Result<StagedFile, StageError>?
    stage(emlProvider, 0) { emlResult = $0 }
    guard waitForHarness({ emlResult != nil }), case let .failure(error) = emlResult!, error.message.contains("raw .eml files") else { fatalError("NSItemProvider EML was not rejected before upload") }
    let genericBytes = Data("generic file bytes".utf8), genericFixture = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".bin")
    try genericBytes.write(to: genericFixture)
    defer { try? FileManager.default.removeItem(at: genericFixture) }
    guard let genericProvider = NSItemProvider(contentsOf: genericFixture) else { fatalError("could not create generic item provider") }
    var genericResult: Result<StagedFile, StageError>?
    stage(genericProvider, 0) { genericResult = $0 }
    guard waitForHarness({ genericResult != nil }), case let .success(genericFile) = genericResult!, (try? Data(contentsOf: genericFile.url)) == genericBytes else { fatalError("NSItemProvider generic file bytes changed") }
    try? FileManager.default.removeItem(at: genericFile.url)

    let credential = Credential(baseURL: "https://example.invalid", token: "harness-token", ownerID: "harness-owner")
    func stagedFile(_ name: String, _ index: Int) throws -> StagedFile {
      let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + "-" + name)
      try Data("harness".utf8).write(to: url)
      return StagedFile(index: index, url: url, name: name, mime: "application/pdf")
    }
    let first = try stagedFile("first.pdf", 0), second = try stagedFile("second.pdf", 1)
    let uploadController = ShareViewController()
    defer { uploadController.session?.invalidateAndCancel(); uploadController.cleanup() }
    uploadController.staged = [first, second]
    uploadController.acceptedCredential = credential
    uploadController.session = uploadController.harnessSession()
    HarnessURLProtocol.configure([
      .init(status: 200, data: queued, hold: false),
      .init(status: 503, data: Data(), hold: false),
      .init(status: 200, data: queued, hold: false),
    ])
    uploadController.begin(files: [first, second], credential: credential, base: URL(string: credential.baseURL)!)
    guard waitForHarness({ uploadController.failures.count == 1 && !uploadController.retry.isHidden }),
          uploadController.failures.first?.file.name == "second.pdf", HarnessURLProtocol.requestCount == 2 else { fatalError("partial upload failure was not retained for retry") }

    let beforeNoAuthRetry = HarnessURLProtocol.requestCount
    guard uploadController.readCredential() == nil else { fatalError("harness unexpectedly found a share credential") }
    uploadController.retryFailed()
    guard HarnessURLProtocol.requestCount == beforeNoAuthRetry else { fatalError("retry uploaded without a stored credential") }

    let retryFiles = uploadController.failures.map(\.file)
    guard retryFiles.map(\.name) == ["second.pdf"] else { fatalError("retry selected an already accepted item") }
    uploadController.failures = []
    uploadController.begin(files: retryFiles, credential: credential, base: URL(string: credential.baseURL)!)
    guard waitForHarness({ HarnessURLProtocol.requestCount == 3 && uploadController.failures.isEmpty }),
          HarnessURLProtocol.requestCount == 3 else { fatalError("retry did not send exactly the failed item") }

    let cancellable = try stagedFile("cancel.pdf", 0)
    let cancelController = ShareViewController()
    defer { cancelController.session?.invalidateAndCancel(); cancelController.cleanup() }
    cancelController.staged = [cancellable]
    cancelController.session = cancelController.harnessSession()
    HarnessURLProtocol.configure([.init(status: 200, data: queued, hold: true)])
    cancelController.begin(files: [cancellable], credential: credential, base: URL(string: credential.baseURL)!)
    guard waitForHarness({ HarnessURLProtocol.requestCount == 1 && cancelController.currentBody != nil }) else { fatalError("cancellation upload did not start") }
    cancelController.cancelShare()
    guard cancelController.cancel.isHidden == false, cancelController.currentBody == nil, cancelController.staged.isEmpty,
          !FileManager.default.fileExists(atPath: cancellable.url.path), waitForHarness({ HarnessURLProtocol.stopCount > 0 }) else { fatalError("cancellation did not retain its control or clean up") }
  }
}

@main
private struct ShareExtensionHarness {
  static func main() throws {
    try ShareViewController().runHarness()
    print("share-extension-harness: passed")
  }
}
#endif
