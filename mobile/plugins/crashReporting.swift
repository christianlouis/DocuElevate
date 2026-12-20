{ options in
    let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0"
    let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "0"
    options.dsn = "PUBLIC_DSN"
    options.releaseName = "org.docuelevate.mobile@\(version)+\(build)"
    options.dist = build
    options.sendDefaultPii = false
    options.enableAutoSessionTracking = false
    options.enableAutoPerformanceTracing = false
    options.enableSwizzling = false
    options.enableNetworkTracking = false
    options.enableCaptureFailedRequests = false
    options.enableAutoBreadcrumbTracking = false
    options.enableAppHangTracking = false
    options.enableWatchdogTerminationTracking = false
    options.beforeBreadcrumb = { _ in nil }
    options.beforeSend = { event in
        event.user = nil
        event.message = nil
        event.request = nil
        event.error = nil
        event.breadcrumbs = nil
        event.transaction = nil
        event.context = nil
        event.extra = nil
        event.fingerprint = nil
        event.tags = ["component": Bundle.main.bundleIdentifier ?? "mobile"]
        event.exceptions?.forEach {
            $0.value = "Native crash"
            $0.mechanism?.data = nil
            $0.mechanism?.desc = nil
            $0.mechanism?.helpLink = nil
        }
        event.threads?.forEach { $0.name = nil }
        return event
    }
}
