{ options ->
    options.dsn = "PUBLIC_DSN"
    options.release = "org.docuelevate.mobile@" + BuildConfig.VERSION_NAME + "+" + BuildConfig.VERSION_CODE
    options.dist = BuildConfig.VERSION_CODE.toString()
    options.setSendDefaultPii(false)
    options.setEnableAutoSessionTracking(false)
    options.setAnrEnabled(false)
    options.setAttachScreenshot(false)
    options.setAttachViewHierarchy(false)
    options.setBeforeBreadcrumb { _, _ -> null }
    options.setBeforeSend { event, _ ->
        event.user = null
        event.message = null
        event.request = null
        event.breadcrumbs = null
        event.transaction = null
        event.contexts.clear()
        event.setExtras(null)
        event.tags = null
        event.fingerprints = null
        event.exceptions?.forEach {
            it.value = "Native crash"
            it.mechanism?.data = null
            it.mechanism?.description = null
            it.mechanism?.helpLink = null
        }
        event.threads?.forEach { it.name = null }
        event
    }
}
