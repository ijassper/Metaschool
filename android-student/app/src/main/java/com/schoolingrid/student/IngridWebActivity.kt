package com.schoolingrid.student

import android.annotation.SuppressLint
import android.app.Activity
import android.app.ActivityManager
import android.app.AlertDialog
import android.content.ClipData
import android.content.ClipboardManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ActivityInfo
import android.graphics.Bitmap
import android.graphics.Canvas
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import android.provider.MediaStore
import android.webkit.JavascriptInterface
import android.view.View
import android.view.HapticFeedbackConstants
import android.view.WindowManager
import android.window.OnBackInvokedCallback
import android.window.OnBackInvokedDispatcher
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.ValueCallback
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.FileProvider
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import com.google.mlkit.vision.documentscanner.GmsDocumentScannerOptions
import com.google.mlkit.vision.documentscanner.GmsDocumentScanning
import com.google.mlkit.vision.documentscanner.GmsDocumentScanningResult
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.time.Instant
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.roundToInt

class IngridWebActivity : Activity() {
    private lateinit var webView: WebView
    private lateinit var progressBar: ProgressBar
    private lateinit var captureStatusText: TextView
    private lateinit var nativeExamHeader: View
    private lateinit var appPageTitleText: TextView
    private lateinit var studentIdentityText: TextView
    private lateinit var dashboardSwipeRefresh: SwipeRefreshLayout
    private var captureActive = false
    private var screenLockedCaptureStopped = false
    private var awaitingCapturePermission = false
    @Volatile private var kioskModeActive = false
    private var kioskExpected = false
    private var pinningLossReported = false
    private var authenticatedScreenshotProtectionActive = false
    private var examScreenshotProtectionActive = false
    private var reportedBackground = false
    private var eventUrl = ""
    private var eventCsrfToken = ""
    private var eventCookie = ""
    private var captureStateReceiverRegistered = false
    private val captureHandler = Handler(Looper.getMainLooper())
    private val dashboardRefreshHandler = Handler(Looper.getMainLooper())
    private val captureExecutor = Executors.newSingleThreadExecutor()
    private val frameEncoding = AtomicBoolean(false)
    private var secureModeAttempt = 0
    private var pinningGuideShownForPage = false
    private var fileChooserCallback: ValueCallback<Array<Uri>>? = null
    private var pendingCameraUri: Uri? = null
    private var finalSubmissionInProgress = false
    private var finalSubmissionBackedUp = false
    private var pageLoading = false
    @Volatile private var activityInForeground = false
    @Volatile private var examWindowHasFocus = false
    private var updateCheckInFlight = false
    private var lastUpdateCheckAt = 0L
    private var pendingUpdate: AvailableUpdate? = null
    private var updateDialog: AlertDialog? = null
    private var returningFromBackground = false
    private val clipboardManager by lazy { getSystemService(ClipboardManager::class.java) }
    private var clipboardProtectionActive = false
    private var clipboardClearInProgress = false
    private var lastClipboardBlockedLogAt = 0L
    private var currentCaptureUiState = CaptureUiState.STOPPED
    private val captureStatusClockFormatter = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss")
    private val captureStatusClockRunnable = object : Runnable {
        override fun run() {
            if (currentCaptureUiState != CaptureUiState.RECORDING) return
            renderRecordingStatus()
            captureHandler.postDelayed(this, CAPTURE_STATUS_CLOCK_INTERVAL_MS)
        }
    }
    private val clipboardChangedListener = ClipboardManager.OnPrimaryClipChangedListener {
        if (clipboardProtectionActive && !clipboardClearInProgress) {
            clearProtectedClipboard("CHANGED")
        }
    }
    private val dashboardRefreshRunnable = object : Runnable {
        override fun run() {
            if (isDashboardPage() && !pageLoading && !hasActiveExamSession()) {
                webView.reload()
            }
            dashboardRefreshHandler.postDelayed(this, DASHBOARD_REFRESH_INTERVAL_MS)
        }
    }
    private val captureRunnable = object : Runnable {
        override fun run() {
            if (!captureActive) return
            captureSecureAppFrame()
            captureHandler.postDelayed(this, CAPTURE_INTERVAL_MS)
        }
    }
    private val securityMonitorRunnable = object : Runnable {
        override fun run() {
            if (!captureActive) return
            if (kioskExpected) {
                val manager = getSystemService(ActivityManager::class.java)
                val pinned = manager.lockTaskModeState != ActivityManager.LOCK_TASK_MODE_NONE
                if (!pinned && !pinningLossReported) {
                    pinningLossReported = true
                    kioskModeActive = false
                    ProctorEventReporter.send(
                        eventUrl,
                        eventCsrfToken,
                        eventCookie,
                        "PINNING_RELEASED",
                        getString(R.string.security_pinning_released_message),
                    )
                } else if (pinned && pinningLossReported) {
                    pinningLossReported = false
                    kioskModeActive = true
                    ProctorEventReporter.send(
                        eventUrl,
                        eventCsrfToken,
                        eventCookie,
                        "SECURITY_ACTIVE",
                    )
                }
            }
            captureHandler.postDelayed(this, SECURITY_CHECK_INTERVAL_MS)
        }
    }
    private val captureStateReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            when (intent?.getStringExtra(ProctorCaptureService.EXTRA_CAPTURE_STATE)) {
                ProctorCaptureService.CAPTURE_STATE_STARTED -> {
                    captureActive = true
                    screenLockedCaptureStopped = false
                    showCaptureStatus(CaptureUiState.RECORDING)
                    notifyCaptureStateChanged(true, "")
                }
                ProctorCaptureService.CAPTURE_STATE_BUFFERING -> {
                    showCaptureStatus(
                        CaptureUiState.BUFFERING,
                        intent.getIntExtra(ProctorCaptureService.EXTRA_PENDING_COUNT, 0),
                    )
                }
                ProctorCaptureService.CAPTURE_STATE_TRANSMITTING -> {
                    showCaptureStatus(CaptureUiState.RECORDING)
                }
                ProctorCaptureService.CAPTURE_STATE_STOPPED -> {
                    captureActive = false
                    reportedBackground = false
                    val stopMessage = intent.getStringExtra(ProctorCaptureService.EXTRA_CAPTURE_MESSAGE)
                        ?: "화면 녹화가 중단되었습니다."
                    screenLockedCaptureStopped = stopMessage.contains("화면 잠금")
                    leaveSecureMode()
                    showCaptureStatus(CaptureUiState.STOPPED)
                    notifyCaptureStateChanged(false, stopMessage)
                }
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_ingrid_web)

        webView = findViewById(R.id.ingridWebView)
        progressBar = findViewById(R.id.webProgress)
        captureStatusText = findViewById(R.id.captureStatusText)
        nativeExamHeader = findViewById(R.id.nativeExamHeader)
        appPageTitleText = findViewById(R.id.appPageTitleText)
        studentIdentityText = findViewById(R.id.studentIdentityText)
        dashboardSwipeRefresh = findViewById(R.id.dashboardSwipeRefresh)
        dashboardSwipeRefresh.setColorSchemeResources(R.color.ingrid_purple)
        dashboardSwipeRefresh.setOnChildScrollUpCallback { _, _ ->
            webView.canScrollVertically(-1)
        }
        dashboardSwipeRefresh.setOnRefreshListener {
            if (isDashboardPage() && !pageLoading && !hasActiveExamSession()) {
                webView.reload()
            } else {
                dashboardSwipeRefresh.isRefreshing = false
            }
        }
        registerCaptureStateReceiver()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            onBackInvokedDispatcher.registerOnBackInvokedCallback(
                OnBackInvokedDispatcher.PRIORITY_DEFAULT,
                OnBackInvokedCallback { handleBackNavigation() },
            )
        }

        CookieManager.getInstance().apply {
            setAcceptCookie(true)
            setAcceptThirdPartyCookies(webView, true)
        }

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            useWideViewPort = true
            loadWithOverviewMode = false
            textZoom = 100
            builtInZoomControls = false
            displayZoomControls = false
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            userAgentString = "$userAgentString IngridStudentAndroid/${currentVersionName()}"
        }
        webView.addJavascriptInterface(AndroidExamBridge(), "IngridAndroid")

        webView.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView, url: String, favicon: Bitmap?) {
                updatePageOrientation(url)
                nativeExamHeader.visibility = if (isExamPageUrl(url)) View.VISIBLE else View.GONE
                if (!isExamPageUrl(url)) resetNativeExamHeader()
                pageLoading = true
                dashboardSwipeRefresh.isEnabled = isDashboardPage(url)
                progressBar.visibility = View.VISIBLE
                pinningGuideShownForPage = false
                updateAuthenticatedScreenshotProtection(url)
                if (hasActiveExamSession() && !isExamPageUrl(url)) stopExamSession()
            }

            override fun onPageFinished(view: WebView, url: String) {
                pageLoading = false
                dashboardSwipeRefresh.isRefreshing = false
                dashboardSwipeRefresh.isEnabled = isDashboardPage(url)
                CookieManager.getInstance().flush()
                updateAuthenticatedScreenshotProtection(url)
                if (isDashboardPage(url) || isUpdateRequiredPage(url)) {
                    showPendingUpdateIfSafe()
                }
                checkForAppUpdateIfDue()
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (!request.isForMainFrame || !finalSubmissionInProgress) return
                val canReturnHome = finalSubmissionBackedUp
                stopExamSession()
                if (canReturnHome) {
                    Toast.makeText(this@IngridWebActivity, "답안을 기기에 보관했습니다. 과제를 다시 열어 제출을 확인해 주세요.", Toast.LENGTH_LONG).show()
                    view.loadUrl("https://schoolingrid.com$DASHBOARD_PATH/")
                }
            }

            override fun shouldOverrideUrlLoading(
                view: WebView,
                request: WebResourceRequest,
            ): Boolean {
                val uri = request.url
                if (uri.scheme == "https" && isIngridHost(uri.host)) return false
                if (!request.isForMainFrame) {
                    // Reference players stay inside the exam WebView and cannot launch external apps.
                    val examPage = view.url?.let(Uri::parse)
                    val isExamPage = examPage?.let {
                        it.scheme == "https" && isIngridHost(it.host) && it.path.orEmpty().startsWith(EXAM_PATH_PREFIX)
                    } == true
                    return !(isExamPage && uri.scheme == "https" && uri.host == "www.youtube-nocookie.com" &&
                        YOUTUBE_EMBED_PATH.matches(uri.path.orEmpty()))
                }
                if (uri.scheme == "http" || uri.scheme == "https") {
                    if (kioskModeActive || awaitingCapturePermission) {
                        Toast.makeText(
                            this@IngridWebActivity,
                            R.string.secure_mode_external_blocked,
                            Toast.LENGTH_SHORT,
                        ).show()
                        return true
                    }
                    startActivity(Intent(Intent.ACTION_VIEW, uri))
                    return true
                }
                return true
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView, newProgress: Int) {
                progressBar.progress = newProgress
                progressBar.visibility = if (newProgress >= 100) View.GONE else View.VISIBLE
            }

            override fun onShowFileChooser(
                webView: WebView,
                filePathCallback: ValueCallback<Array<Uri>>,
                fileChooserParams: FileChooserParams,
            ): Boolean {
                fileChooserCallback?.onReceiveValue(null)
                fileChooserCallback = filePathCallback
                val isNotebookImageRequest =
                    isCourseNotebookUploadPage(webView.url) && acceptsImages(fileChooserParams)
                return if (isNotebookImageRequest) {
                    clearNativeDocumentScanMarker()
                    if (fileChooserParams.isCaptureEnabled) {
                        showDocumentScanGuide()
                    } else {
                        launchDocumentScanner(allowCameraFallback = false)
                    }
                    true
                } else {
                    launchLegacyImageChooser(fileChooserParams.mode == FileChooserParams.MODE_OPEN_MULTIPLE)
                }
            }
        }

        if (savedInstanceState == null) {
            webView.loadUrl(LOGIN_URL)
        } else {
            webView.restoreState(savedInstanceState)
        }
    }

    override fun onStart() {
        super.onStart()
        activityInForeground = true
        if (!pageLoading) {
            if (isDashboardPage() || isUpdateRequiredPage()) showPendingUpdateIfSafe()
            checkForAppUpdateIfDue()
        }
        dashboardRefreshHandler.removeCallbacks(dashboardRefreshRunnable)
        if (returningFromBackground && isDashboardPage() && !pageLoading && !hasActiveExamSession()) {
            webView.reload()
        }
        returningFromBackground = false
        dashboardRefreshHandler.postDelayed(
            dashboardRefreshRunnable,
            DASHBOARD_REFRESH_INTERVAL_MS,
        )
        if (captureActive && reportedBackground) {
            reportedBackground = false
            updateCaptureContext(false)
            ProctorEventReporter.send(eventUrl, eventCsrfToken, eventCookie, "APP_FOREGROUND")
        }
        if (screenLockedCaptureStopped && isExamPageUrl(webView.url.orEmpty())) {
            notifyCaptureStateChanged(false, "화면 잠금으로 녹화를 일시중지했습니다. 다시 시작해 주세요.")
        }
    }

    @Deprecated("Deprecated in Android")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == DOCUMENT_SCANNER_REQUEST) {
            val pages = if (resultCode == RESULT_OK) {
                GmsDocumentScanningResult.fromActivityResultIntent(data)?.pages.orEmpty()
            } else {
                emptyList()
            }
            val result = pages.map { it.imageUri }.take(MAX_DOCUMENT_SCAN_PAGES).toTypedArray()
            if (result.isNotEmpty()) {
                notifyNativeDocumentScanReady(result.size)
                webView.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
                Toast.makeText(this, getString(R.string.document_scan_complete, result.size), Toast.LENGTH_LONG).show()
            }
            completeFileChooser(result.ifEmpty { null })
            return
        }
        if (requestCode == NOTE_FILE_CHOOSER_REQUEST) {
            val result = if (resultCode != RESULT_OK) {
                null
            } else {
                data?.clipData?.let { clip ->
                    Array(clip.itemCount.coerceAtMost(MAX_DOCUMENT_SCAN_PAGES)) { index ->
                        clip.getItemAt(index).uri
                    }
                } ?: data?.data?.let { arrayOf(it) }
                    ?: pendingCameraUri?.let { arrayOf(it) }
            }
            completeFileChooser(result)
            return
        }
        super.onActivityResult(requestCode, resultCode, data)
    }

    private fun acceptsImages(params: WebChromeClient.FileChooserParams): Boolean =
        params.acceptTypes.filter { it.isNotBlank() }.let { types ->
            types.isEmpty() || types.any { it == "image/*" || it.startsWith("image/") }
        }

    private fun isCourseNotebookUploadPage(url: String?): Boolean {
        val uri = runCatching { Uri.parse(url.orEmpty()) }.getOrNull() ?: return false
        if (uri.scheme != "https" || !isIngridHost(uri.host)) return false
        return COURSE_NOTEBOOK_UPLOAD_PATH.matches(uri.path.orEmpty())
    }

    private fun updatePageOrientation(url: String?) {
        val uri = runCatching { Uri.parse(url.orEmpty()) }.getOrNull()
        val isNotebookReader = uri?.scheme == "https" && isIngridHost(uri.host) &&
            COURSE_NOTEBOOK_READER_PATH.matches(uri.path.orEmpty())
        val orientation = if (isNotebookReader) {
            ActivityInfo.SCREEN_ORIENTATION_SENSOR
        } else {
            ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
        }
        if (requestedOrientation != orientation) requestedOrientation = orientation
    }

    private fun showDocumentScanGuide() {
        AlertDialog.Builder(this)
            .setTitle(R.string.document_scan_guide_title)
            .setMessage(R.string.document_scan_guide_message)
            .setPositiveButton(R.string.document_scan_guide_start) { _, _ -> launchDocumentScanner() }
            .setNegativeButton(android.R.string.cancel) { _, _ -> completeFileChooser(null) }
            .setOnCancelListener { completeFileChooser(null) }
            .show()
    }

    private fun launchDocumentScanner(allowCameraFallback: Boolean = true) {
        val options = GmsDocumentScannerOptions.Builder()
            .setGalleryImportAllowed(true)
            .setPageLimit(MAX_DOCUMENT_SCAN_PAGES)
            .setResultFormats(GmsDocumentScannerOptions.RESULT_FORMAT_JPEG)
            .setScannerMode(GmsDocumentScannerOptions.SCANNER_MODE_FULL)
            .build()
        GmsDocumentScanning.getClient(options).getStartScanIntent(this)
            .addOnSuccessListener { sender ->
                if (isFinishing || isDestroyed || fileChooserCallback == null) return@addOnSuccessListener
                try {
                    startIntentSenderForResult(
                        sender, DOCUMENT_SCANNER_REQUEST, null, 0, 0, 0,
                    )
                } catch (_: Exception) {
                    showScannerFallback(allowCameraFallback)
                }
            }
            .addOnFailureListener { showScannerFallback(allowCameraFallback) }
    }

    private fun showScannerFallback(allowCameraFallback: Boolean) {
        if (isFinishing || isDestroyed || fileChooserCallback == null) return
        if (!allowCameraFallback) {
            Toast.makeText(this, R.string.document_scanner_import_failed, Toast.LENGTH_LONG).show()
            completeFileChooser(null)
            return
        }
        Toast.makeText(this, R.string.document_scanner_fallback, Toast.LENGTH_LONG).show()
        if (!launchLegacyImageChooser(true)) completeFileChooser(null)
    }

    private fun launchLegacyImageChooser(allowMultiple: Boolean): Boolean {
        val photoFile = File.createTempFile("ingrid-note-", ".jpg", cacheDir)
        pendingCameraUri = FileProvider.getUriForFile(
            this, "${packageName}.fileprovider", photoFile,
        )
        val cameraIntent = Intent(MediaStore.ACTION_IMAGE_CAPTURE).apply {
            putExtra(MediaStore.EXTRA_OUTPUT, pendingCameraUri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
        }
        val galleryIntent = Intent(Intent.ACTION_GET_CONTENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            type = "image/*"
            putExtra(Intent.EXTRA_ALLOW_MULTIPLE, allowMultiple)
        }
        val chooser = Intent.createChooser(
            galleryIntent, getString(R.string.note_photo_chooser_title),
        ).apply { putExtra(Intent.EXTRA_INITIAL_INTENTS, arrayOf(cameraIntent)) }
        return try {
            startActivityForResult(chooser, NOTE_FILE_CHOOSER_REQUEST)
            true
        } catch (_: Exception) {
            completeFileChooser(null)
            false
        }
    }

    private fun notifyNativeDocumentScanReady(pageCount: Int) {
        webView.evaluateJavascript(
            "(function(){var input=document.getElementById('nativeDocumentScan');" +
                "if(input){input.value='1';input.dataset.pageCount='$pageCount';}})();",
            null,
        )
    }

    private fun clearNativeDocumentScanMarker() {
        webView.evaluateJavascript(
            "(function(){var input=document.getElementById('nativeDocumentScan');" +
                "if(input){input.value='';delete input.dataset.pageCount;}})();",
            null,
        )
    }

    private fun completeFileChooser(result: Array<Uri>?) {
        fileChooserCallback?.onReceiveValue(result)
        fileChooserCallback = null
        pendingCameraUri = null
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        examWindowHasFocus = hasFocus
    }

    override fun onStop() {
        activityInForeground = false
        returningFromBackground = true
        dashboardRefreshHandler.removeCallbacks(dashboardRefreshRunnable)
        if (captureActive && !awaitingCapturePermission && !isChangingConfigurations) {
            reportedBackground = true
            updateCaptureContext(true)
            ProctorEventReporter.send(eventUrl, eventCsrfToken, eventCookie, "APP_BACKGROUND")
        }
        super.onStop()
    }

    @SuppressLint("GestureBackNavigation")
    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        handleBackNavigation()
    }

    private fun handleBackNavigation() {
        if (kioskModeActive || awaitingCapturePermission) {
            Toast.makeText(this, R.string.secure_mode_external_blocked, Toast.LENGTH_SHORT).show()
            return
        }
        if (webView.canGoBack()) webView.goBack() else finish()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        webView.saveState(outState)
        super.onSaveInstanceState(outState)
    }

    override fun onDestroy() {
        updateDialog?.dismiss()
        if (isFinishing) stopExamSession()
        disableClipboardProtection()
        captureHandler.removeCallbacksAndMessages(null)
        dashboardRefreshHandler.removeCallbacksAndMessages(null)
        captureExecutor.shutdownNow()
        if (captureStateReceiverRegistered) {
            unregisterReceiver(captureStateReceiver)
            captureStateReceiverRegistered = false
        }
        webView.apply {
            stopLoading()
            webChromeClient = null
            destroy()
        }
        super.onDestroy()
    }

    private fun notifyCaptureResult(success: Boolean, message: String) {
        val escaped = message
            .replace("\\", "\\\\")
            .replace("'", "\\'")
            .replace("\n", "\\n")
        webView.evaluateJavascript(
            "window.onIngridCaptureResult && window.onIngridCaptureResult(${success}, '$escaped');",
            null,
        )
    }

    private fun notifyCaptureStateChanged(active: Boolean, message: String) {
        val escaped = message
            .replace("\\", "\\\\")
            .replace("'", "\\'")
            .replace("\n", "\\n")
        webView.evaluateJavascript(
            "window.onIngridCaptureStateChanged && window.onIngridCaptureStateChanged(${active}, '$escaped');",
            null,
        )
    }

    private fun showCaptureStatus(state: CaptureUiState, pendingCount: Int = 0) {
        currentCaptureUiState = state
        captureHandler.removeCallbacks(captureStatusClockRunnable)
        captureStatusText.visibility = View.VISIBLE
        when (state) {
            CaptureUiState.RECORDING -> {
                renderRecordingStatus()
                captureStatusText.setTextColor(android.graphics.Color.rgb(217, 52, 71))
                captureHandler.postDelayed(
                    captureStatusClockRunnable,
                    CAPTURE_STATUS_CLOCK_INTERVAL_MS,
                )
            }
            CaptureUiState.BUFFERING -> {
                captureStatusText.text = getString(
                    R.string.capture_status_buffering,
                    pendingCount.coerceAtLeast(1),
                )
                captureStatusText.setTextColor(android.graphics.Color.rgb(193, 103, 0))
            }
            CaptureUiState.STOPPED -> {
                captureStatusText.text = getString(R.string.capture_status_stopped)
                captureStatusText.setTextColor(android.graphics.Color.rgb(217, 52, 71))
            }
        }
    }

    private fun renderRecordingStatus() {
        captureStatusText.text = getString(
            R.string.capture_status_recording,
            LocalDateTime.now().format(captureStatusClockFormatter),
        )
    }

    @SuppressLint("UnspecifiedRegisterReceiverFlag")
    private fun registerCaptureStateReceiver() {
        val filter = IntentFilter(ProctorCaptureService.ACTION_CAPTURE_STATE_CHANGED)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(captureStateReceiver, filter, RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("DEPRECATION")
            registerReceiver(captureStateReceiver, filter)
        }
        captureStateReceiverRegistered = true
    }

    private inner class AndroidExamBridge {
        @JavascriptInterface
        fun updateExamHeader(identity: String) {
            runOnUiThread {
                appPageTitleText.text = getString(R.string.answer_page_title)
                studentIdentityText.text = identity.trim().take(100)
                studentIdentityText.visibility = if (identity.isBlank()) View.GONE else View.VISIBLE
            }
        }

        @JavascriptInterface
        fun requestScreenCapture(uploadUrl: String, eventUrl: String, csrfToken: String) {
            runOnUiThread {
                webView.evaluateJavascript(
                    "(() => (document.querySelector('.exam-student-identity')?.textContent || '').trim().split('·')[0].trim())()",
                ) { encodedName ->
                    val pageName = runCatching {
                        JSONArray("[$encodedName]").optString(0).trim()
                    }.getOrDefault("")
                    beginScreenCapture(
                        uploadUrl,
                        eventUrl,
                        csrfToken,
                        pageName.ifBlank { "학생" },
                    )
                }
            }
        }

        @JavascriptInterface
        fun requestScreenCaptureWithStudent(
            uploadUrl: String,
            eventUrl: String,
            csrfToken: String,
            studentName: String,
        ) {
            beginScreenCapture(uploadUrl, eventUrl, csrfToken, studentName, CAPTURE_SCOPE_FULL_DISPLAY)
        }

        @JavascriptInterface
        fun requestConfiguredScreenCapture(
            uploadUrl: String,
            eventUrl: String,
            csrfToken: String,
            studentName: String,
            captureScope: String,
        ) {
            beginScreenCapture(
                uploadUrl,
                eventUrl,
                csrfToken,
                studentName,
                captureScope,
                EXAM_MODE_CLOSED_LOCK,
            )
        }

        @JavascriptInterface
        fun requestExamScreenCapture(
            uploadUrl: String,
            eventUrl: String,
            csrfToken: String,
            studentName: String,
            captureScope: String,
            examMode: String,
        ) {
            beginScreenCapture(uploadUrl, eventUrl, csrfToken, studentName, captureScope, examMode)
        }

        @JavascriptInterface
        fun isExamWindowActive(): Boolean {
            return activityInForeground && examWindowHasFocus && kioskModeActive &&
                getSystemService(ActivityManager::class.java).lockTaskModeState != ActivityManager.LOCK_TASK_MODE_NONE
        }

        @JavascriptInterface
        fun requestExamSecurity(examMode: String) {
            runOnUiThread {
                val normalizedExamMode = normalizeExamMode(examMode)
                updateClipboardProtection(normalizedExamMode)
                val requiresKiosk = normalizedExamMode.startsWith("CLOSED_")
                val requiresScreenshotProtection = requiresKiosk || normalizedExamMode.endsWith("_LOCK")
                examScreenshotProtectionActive = requiresScreenshotProtection
                applyScreenshotProtection()
                if (!requiresKiosk) {
                    kioskModeActive = false
                    notifyExamSecurityResult(true, "")
                    return@runOnUiThread
                }
                awaitingCapturePermission = true
                runCatching { startLockTask() }.onFailure {
                    failStandaloneSecurityStart()
                    return@runOnUiThread
                }
                secureModeAttempt = 0
                waitForStandaloneSecureMode()
            }
        }

        @JavascriptInterface
        fun showAppPinningGuide() {
            runOnUiThread {
                if (pinningGuideShownForPage || isFinishing) return@runOnUiThread
                pinningGuideShownForPage = true
                AlertDialog.Builder(this@IngridWebActivity)
                    .setTitle(R.string.pinning_guide_title)
                    .setMessage(R.string.pinning_guide_message)
                    .setPositiveButton(R.string.pinning_guide_open_settings) { _, _ ->
                        val intent = Intent(Settings.ACTION_SECURITY_SETTINGS)
                        runCatching { startActivity(intent) }.onFailure {
                            startActivity(Intent(Settings.ACTION_SETTINGS))
                        }
                    }
                    .setNegativeButton(R.string.pinning_guide_already_enabled, null)
                    .show()
            }
        }

        private fun beginScreenCapture(
            uploadUrl: String,
            eventUrl: String,
            csrfToken: String,
            studentName: String,
            captureScope: String = CAPTURE_SCOPE_FULL_DISPLAY,
            examMode: String = EXAM_MODE_CLOSED_LOCK,
        ) {
            runOnUiThread {
                val uri = Uri.parse(uploadUrl)
                val eventUri = Uri.parse(eventUrl)
                if (uri.scheme != "https" || !isIngridHost(uri.host) ||
                    eventUri.scheme != "https" || !isIngridHost(eventUri.host)
                ) {
                    notifyCaptureResult(false, getString(R.string.invalid_capture_url))
                    return@runOnUiThread
                }
                if (captureActive) {
                    notifyCaptureResult(true, "")
                    return@runOnUiThread
                }
                val normalizedExamMode = normalizeExamMode(examMode)
                updateClipboardProtection(normalizedExamMode)
                val requiresKiosk = normalizedExamMode.startsWith("CLOSED_")
                val requiresScreenshotProtection = requiresKiosk || normalizedExamMode.endsWith("_LOCK")
                examScreenshotProtectionActive = requiresScreenshotProtection
                applyScreenshotProtection()

                if (!requiresKiosk) {
                    awaitingCapturePermission = false
                    kioskModeActive = false
                    startSecureCapture(uploadUrl, eventUrl, csrfToken, studentName.take(40), false)
                    return@runOnUiThread
                }

                awaitingCapturePermission = true
                runCatching { startLockTask() }.onFailure {
                    failSecureModeStart()
                    return@runOnUiThread
                }
                secureModeAttempt = 0
                waitForSecureMode(uploadUrl, eventUrl, csrfToken, studentName.take(40))
            }
        }

        @JavascriptInterface
        fun beginFinalSubmission(backedUp: Boolean) {
            runOnUiThread {
                if (isExamPageUrl(webView.url.orEmpty())) {
                    finalSubmissionInProgress = true
                    finalSubmissionBackedUp = backedUp
                }
            }
        }

        @JavascriptInterface
        fun endFinalSubmission() {
            runOnUiThread {
                finalSubmissionInProgress = false
                finalSubmissionBackedUp = false
            }
        }

        @JavascriptInterface
        fun stopScreenCapture() {
            runOnUiThread {
                stopExamSession()
            }
        }
    }

    private fun hasActiveExamSession(): Boolean {
        return captureActive || kioskModeActive || examScreenshotProtectionActive || awaitingCapturePermission
    }

    private fun isExamPageUrl(url: String): Boolean {
        val uri = runCatching { Uri.parse(url) }.getOrNull() ?: return false
        return isIngridHost(uri.host) && uri.path.orEmpty().startsWith(EXAM_PATH_PREFIX)
    }

    private fun isDashboardPage(url: String? = webView.url): Boolean {
        val uri = runCatching { Uri.parse(url.orEmpty()) }.getOrNull() ?: return false
        return isIngridHost(uri.host) && uri.path.orEmpty().trimEnd('/') == DASHBOARD_PATH
    }

    private fun isUpdateRequiredPage(url: String? = webView.url): Boolean {
        val uri = runCatching { Uri.parse(url.orEmpty()) }.getOrNull() ?: return false
        return isIngridHost(uri.host) && uri.path.orEmpty().trimEnd('/') == UPDATE_REQUIRED_PATH
    }

    private fun checkForAppUpdateIfDue() {
        if (!activityInForeground || pageLoading || hasActiveExamSession() ||
            (!isDashboardPage() && !isUpdateRequiredPage()) ||
            fileChooserCallback != null || updateCheckInFlight || pendingUpdate != null
        ) return
        val now = SystemClock.elapsedRealtime()
        if (lastUpdateCheckAt != 0L && now - lastUpdateCheckAt < UPDATE_CHECK_INTERVAL_MS) return
        lastUpdateCheckAt = now
        updateCheckInFlight = true
        Thread {
            val available = runCatching {
                val connection = (URL(APP_VERSION_URL).openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = 5_000
                    readTimeout = 5_000
                    useCaches = false
                    setRequestProperty("Accept", "application/json")
                    setRequestProperty("User-Agent", "IngridStudentAndroid/${currentVersionName()}")
                }
                try {
                    if (connection.responseCode !in 200..299) return@runCatching null
                    val json = JSONObject(connection.inputStream.bufferedReader().use { it.readText() })
                    if (!json.optBoolean("apk_available") ||
                        !json.optString("download_url").startsWith("$INGRID_ORIGIN/")
                    ) return@runCatching null
                    val versionCode = json.optLong("version_code", 0L)
                    val installed = packageManager.getPackageInfo(packageName, 0)
                    @Suppress("DEPRECATION")
                    val installedCode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                        installed.longVersionCode
                    } else installed.versionCode.toLong()
                    if (versionCode <= installedCode) return@runCatching null
                    AvailableUpdate(
                        versionCode,
                        json.optString("version_name", ""),
                    )
                } finally {
                    connection.disconnect()
                }
            }.getOrNull()
            runOnUiThread {
                updateCheckInFlight = false
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (available != null) {
                    pendingUpdate = available
                    showPendingUpdateIfSafe()
                }
            }
        }.start()
    }

    private fun showPendingUpdateIfSafe() {
        val update = pendingUpdate ?: return
        if (!activityInForeground || isFinishing || isDestroyed || pageLoading ||
            (!isDashboardPage() && !isUpdateRequiredPage()) ||
            hasActiveExamSession() || fileChooserCallback != null ||
            updateDialog?.isShowing == true
        ) return
        updateDialog = AlertDialog.Builder(this)
            .setTitle(R.string.update_required_title)
            .setMessage(getString(R.string.update_available_in_session_body, update.versionName))
            .setCancelable(false)
            .setPositiveButton(R.string.update_now) { _, _ ->
                startActivity(Intent(this, MainActivity::class.java).apply {
                    putExtra(MainActivity.EXTRA_INSTALL_UPDATE, true)
                })
                finish()
            }
            .setOnDismissListener { updateDialog = null }
            .show()
    }

    private fun resetNativeExamHeader() {
        appPageTitleText.text = getString(R.string.web_title)
        studentIdentityText.text = ""
        studentIdentityText.visibility = View.GONE
    }

    private fun updateAuthenticatedScreenshotProtection(url: String) {
        val uri = runCatching { Uri.parse(url) }.getOrNull() ?: return
        if (!isIngridHost(uri.host)) return
        val path = uri.path.orEmpty().trimEnd('/')
        when {
            path == LOGIN_PATH -> authenticatedScreenshotProtectionActive = false
            path == DASHBOARD_PATH -> authenticatedScreenshotProtectionActive = true
            path.startsWith(ACTIVITIES_PATH_PREFIX) -> authenticatedScreenshotProtectionActive = true
            path == PROFILE_SETTINGS_PATH -> authenticatedScreenshotProtectionActive = true
        }
        applyScreenshotProtection()
    }

    private fun applyScreenshotProtection() {
        if (authenticatedScreenshotProtectionActive || examScreenshotProtectionActive) {
            window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
        }
    }

    private fun stopExamSession() {
        finalSubmissionInProgress = false
        finalSubmissionBackedUp = false
        if (captureActive) {
            startService(Intent(this, ProctorCaptureService::class.java).apply {
                action = ProctorCaptureService.ACTION_STOP
            })
        }
        captureActive = false
        screenLockedCaptureStopped = false
        reportedBackground = false
        kioskExpected = false
        pinningLossReported = false
        disableClipboardProtection()
        leaveSecureMode()
    }

    private fun updateClipboardProtection(examMode: String) {
        if (examMode == EXAM_MODE_CLOSED_LOCK) {
            if (!clipboardProtectionActive) {
                clipboardProtectionActive = true
                clipboardManager.addPrimaryClipChangedListener(clipboardChangedListener)
            }
            clearProtectedClipboard("INITIAL")
        } else {
            disableClipboardProtection()
        }
    }

    private fun clearProtectedClipboard(reason: String) {
        if (!clipboardProtectionActive || clipboardClearInProgress) return
        if (!clipboardManager.hasPrimaryClip()) return

        clipboardClearInProgress = true
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                clipboardManager.clearPrimaryClip()
            } else {
                clipboardManager.setPrimaryClip(ClipData.newPlainText("", ""))
            }
        } finally {
            clipboardClearInProgress = false
        }

        val now = SystemClock.elapsedRealtime()
        if (now - lastClipboardBlockedLogAt < CLIPBOARD_LOG_INTERVAL_MS) return
        lastClipboardBlockedLogAt = now
        webView.post {
            webView.evaluateJavascript(
                "window.onIngridNativeClipboardBlocked && window.onIngridNativeClipboardBlocked('$reason');",
                null,
            )
        }
    }

    private fun disableClipboardProtection() {
        if (!clipboardProtectionActive) return
        clipboardProtectionActive = false
        clipboardManager.removePrimaryClipChangedListener(clipboardChangedListener)
    }

    private fun waitForSecureMode(
        uploadUrl: String,
        requestedEventUrl: String,
        csrfToken: String,
        studentName: String,
    ) {
        val manager = getSystemService(ActivityManager::class.java)
        if (manager.lockTaskModeState != ActivityManager.LOCK_TASK_MODE_NONE) {
            startSecureCapture(uploadUrl, requestedEventUrl, csrfToken, studentName, true)
            return
        }
        if (++secureModeAttempt >= SECURE_MODE_CHECK_LIMIT) {
            failSecureModeStart()
            return
        }
        captureHandler.postDelayed({
            waitForSecureMode(uploadUrl, requestedEventUrl, csrfToken, studentName)
        }, SECURE_MODE_CHECK_INTERVAL_MS)
    }

    private fun waitForStandaloneSecureMode() {
        val manager = getSystemService(ActivityManager::class.java)
        if (manager.lockTaskModeState != ActivityManager.LOCK_TASK_MODE_NONE) {
            awaitingCapturePermission = false
            kioskModeActive = true
            notifyExamSecurityResult(true, "")
            return
        }
        if (++secureModeAttempt >= SECURE_MODE_CHECK_LIMIT) {
            failStandaloneSecurityStart()
            return
        }
        captureHandler.postDelayed(
            { waitForStandaloneSecureMode() },
            SECURE_MODE_CHECK_INTERVAL_MS,
        )
    }

    private fun startSecureCapture(
        uploadUrl: String,
        requestedEventUrl: String,
        csrfToken: String,
        studentName: String,
        kioskEnabled: Boolean,
    ) {
        awaitingCapturePermission = false
        kioskModeActive = kioskEnabled
        kioskExpected = kioskEnabled
        pinningLossReported = false
        val cookie = CookieManager.getInstance().getCookie(INGRID_ORIGIN).orEmpty()
        eventUrl = requestedEventUrl
        eventCsrfToken = csrfToken
        eventCookie = cookie
        captureActive = true
        startForegroundService(Intent(this, ProctorCaptureService::class.java).apply {
            action = ProctorCaptureService.ACTION_START_SECURE
            putExtra(ProctorCaptureService.EXTRA_UPLOAD_URL, uploadUrl)
            putExtra(ProctorCaptureService.EXTRA_EVENT_URL, requestedEventUrl)
            putExtra(ProctorCaptureService.EXTRA_CSRF_TOKEN, csrfToken)
            putExtra(ProctorCaptureService.EXTRA_COOKIE, cookie)
            putExtra(ProctorCaptureService.EXTRA_STUDENT_NAME, studentName)
            putExtra(ProctorCaptureService.EXTRA_CAPTURE_SCOPE, CAPTURE_SCOPE_SECURE_APP)
        })
        showCaptureStatus(CaptureUiState.RECORDING)
        captureHandler.removeCallbacks(captureRunnable)
        captureHandler.post(captureRunnable)
        captureHandler.removeCallbacks(securityMonitorRunnable)
        captureHandler.post(securityMonitorRunnable)
        ProctorEventReporter.send(
            eventUrl,
            eventCsrfToken,
            eventCookie,
            if (kioskEnabled) "SECURITY_ACTIVE" else "SECURITY_NOT_REQUIRED",
        )
        notifyCaptureResult(true, "")
    }

    private fun failSecureModeStart() {
        awaitingCapturePermission = false
        captureActive = false
        leaveSecureMode()
        notifyCaptureResult(false, getString(R.string.secure_mode_required))
    }

    private fun failStandaloneSecurityStart() {
        awaitingCapturePermission = false
        leaveSecureMode()
        notifyExamSecurityResult(false, getString(R.string.secure_mode_required))
    }

    private fun notifyExamSecurityResult(success: Boolean, message: String) {
        val escaped = message
            .replace("\\", "\\\\")
            .replace("'", "\\'")
            .replace("\n", "\\n")
        webView.evaluateJavascript(
            "window.onIngridExamSecurityResult && window.onIngridExamSecurityResult(${success}, '$escaped');",
            null,
        )
    }

    private fun leaveSecureMode() {
        captureHandler.removeCallbacks(captureRunnable)
        captureHandler.removeCallbacks(securityMonitorRunnable)
        if (kioskModeActive || awaitingCapturePermission) runCatching { stopLockTask() }
        kioskModeActive = false
        kioskExpected = false
        pinningLossReported = false
        examScreenshotProtectionActive = false
        awaitingCapturePermission = false
        applyScreenshotProtection()
    }

    private fun normalizeExamMode(examMode: String): String {
        return when (examMode) {
            EXAM_MODE_CLOSED_LOCK,
            EXAM_MODE_CLOSED_FREE,
            EXAM_MODE_OPEN_LOCK,
            EXAM_MODE_OPEN_FREE
            -> examMode
            else -> EXAM_MODE_CLOSED_LOCK
        }
    }

    private fun captureSecureAppFrame() {
        if (!frameEncoding.compareAndSet(false, true)) return
        val root = findViewById<View>(android.R.id.content)
        val sourceWidth = root.width
        val sourceHeight = root.height
        if (sourceWidth <= 0 || sourceHeight <= 0) {
            frameEncoding.set(false)
            return
        }
        val scale = minOf(1f, MAX_CAPTURE_WIDTH.toFloat() / sourceWidth)
        val bitmap = Bitmap.createBitmap(
            (sourceWidth * scale).roundToInt().coerceAtLeast(1),
            (sourceHeight * scale).roundToInt().coerceAtLeast(1),
            Bitmap.Config.ARGB_8888,
        )
        Canvas(bitmap).apply {
            scale(scale, scale)
            root.draw(this)
        }
        captureExecutor.execute {
            try {
                val output = ByteArrayOutputStream()
                bitmap.compress(Bitmap.CompressFormat.JPEG, JPEG_QUALITY, output)
                val jpeg = output.toByteArray()
                if (jpeg.size <= MAX_SECURE_FRAME_BYTES && captureActive) {
                    startService(Intent(this, ProctorCaptureService::class.java).apply {
                        action = ProctorCaptureService.ACTION_ENQUEUE_SECURE_FRAME
                        putExtra(ProctorCaptureService.EXTRA_JPEG, jpeg)
                        putExtra(ProctorCaptureService.EXTRA_CAPTURED_AT, Instant.now().toString())
                    })
                }
            } finally {
                bitmap.recycle()
                frameEncoding.set(false)
            }
        }
    }

    private fun updateCaptureContext(isAway: Boolean) {
        startService(Intent(this, ProctorCaptureService::class.java).apply {
            action = if (isAway) {
                ProctorCaptureService.ACTION_APP_BACKGROUND
            } else {
                ProctorCaptureService.ACTION_APP_FOREGROUND
            }
            putExtra(ProctorCaptureService.EXTRA_OCCURRED_AT_MILLIS, System.currentTimeMillis())
        })
    }

    private fun isIngridHost(host: String?): Boolean {
        return host == "schoolingrid.com" || host?.endsWith(".schoolingrid.com") == true
    }

    private fun currentVersionName(): String =
        packageManager.getPackageInfo(packageName, 0).versionName.orEmpty()

    companion object {
        private const val INGRID_ORIGIN = "https://schoolingrid.com"
        private const val APP_VERSION_URL = "$INGRID_ORIGIN/accounts/student-app/version/"
        private const val UPDATE_CHECK_INTERVAL_MS = 30_000L
        private const val LOGIN_URL = "https://schoolingrid.com/accounts/login/"
        private const val LOGIN_PATH = "/accounts/login"
        private const val DASHBOARD_PATH = "/accounts/dashboard"
        private const val UPDATE_REQUIRED_PATH = "/accounts/student-app/update-required"
        private const val PROFILE_SETTINGS_PATH = "/accounts/profile-settings"
        private const val ACTIVITIES_PATH_PREFIX = "/activities/"
        private const val EXAM_PATH_PREFIX = "/activities/take/"
        private val YOUTUBE_EMBED_PATH = Regex("/embed/[A-Za-z0-9_-]{11}")
        private const val CAPTURE_SCOPE_FULL_DISPLAY = "FULL_DISPLAY"
        private const val CAPTURE_SCOPE_APP_ONLY = "APP_ONLY"
        private const val CAPTURE_SCOPE_SECURE_APP = "SECURE_APP"
        private const val CAPTURE_INTERVAL_MS = 3_000L
        private const val DASHBOARD_REFRESH_INTERVAL_MS = 30_000L
        private const val CLIPBOARD_LOG_INTERVAL_MS = 3_000L
        private const val CAPTURE_STATUS_CLOCK_INTERVAL_MS = 1_000L
        private const val NOTE_FILE_CHOOSER_REQUEST = 4107
        private const val DOCUMENT_SCANNER_REQUEST = 4108
        private const val MAX_DOCUMENT_SCAN_PAGES = 30
        private val COURSE_NOTEBOOK_UPLOAD_PATH =
            Regex("^/activities/course-notebooks/\\d+/student/?$")
        private val COURSE_NOTEBOOK_READER_PATH =
            Regex("^/activities/course-notebook-pages/\\d+/?$")
        private const val SECURE_MODE_CHECK_INTERVAL_MS = 500L
        private const val SECURITY_CHECK_INTERVAL_MS = 1_000L
        private const val SECURE_MODE_CHECK_LIMIT = 30
        private const val MAX_CAPTURE_WIDTH = 960
        private const val JPEG_QUALITY = 55
        private const val MAX_SECURE_FRAME_BYTES = 480_000
        private const val EXAM_MODE_CLOSED_LOCK = "CLOSED_LOCK"
        private const val EXAM_MODE_CLOSED_FREE = "CLOSED_FREE"
        private const val EXAM_MODE_OPEN_LOCK = "OPEN_LOCK"
        private const val EXAM_MODE_OPEN_FREE = "OPEN_FREE"
    }

    private data class AvailableUpdate(
        val versionCode: Long,
        val versionName: String,
    )

    private enum class CaptureUiState {
        RECORDING,
        BUFFERING,
        STOPPED,
    }
}
