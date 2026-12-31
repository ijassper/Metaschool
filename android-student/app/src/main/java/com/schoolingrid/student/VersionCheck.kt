package com.schoolingrid.student

import android.os.SystemClock
import android.util.Log
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import java.net.UnknownHostException
import java.security.cert.CertPathValidatorException
import java.security.cert.CertificateExpiredException
import java.security.cert.CertificateNotYetValidException
import javax.net.ssl.SSLPeerUnverifiedException
import javax.net.ssl.SSLException
import kotlin.random.Random

internal object VersionCheck {
    private const val ENDPOINT = "https://schoolingrid.com/accounts/student-app/version/"
    private class HttpFailure(val status: Int) : Exception()

    internal enum class TlsFailure(val messageId: Int) {
        DATE(R.string.version_tls_date),
        TRUST(R.string.version_tls_trust),
        IDENTITY(R.string.version_tls_identity),
        HANDSHAKE(R.string.version_tls)
    }

    fun tlsFailure(error: Throwable?): TlsFailure? {
        val causes = generateSequence(error) { it.cause }.take(12).toList()
        val reason = causes.filterIsInstance<CertPathValidatorException>().firstOrNull()?.reason
        return when {
            causes.any { it is CertificateExpiredException || it is CertificateNotYetValidException } ||
                reason == CertPathValidatorException.BasicReason.EXPIRED ||
                reason == CertPathValidatorException.BasicReason.NOT_YET_VALID -> TlsFailure.DATE
            causes.any { it is java.security.cert.CertificateException || it is CertPathValidatorException } -> TlsFailure.TRUST
            causes.any { it is SSLPeerUnverifiedException } -> TlsFailure.IDENTITY
            causes.any { it is SSLException } -> TlsFailure.HANDSHAKE
            else -> null
        }
    }

    fun fetch(version: String, active: () -> Boolean): JSONObject {
        var previous = ""
        for (attempt in 1..3) {
            if (!active()) throw InterruptedException()
            val start = SystemClock.elapsedRealtime()
            var stage = "connect"
            try {
                val connection = URL(ENDPOINT).openConnection() as HttpURLConnection
                try {
                    connection.connectTimeout = 8000
                    connection.readTimeout = 12000
                    connection.useCaches = false
                    connection.instanceFollowRedirects = false
                    connection.setRequestProperty("Accept", "application/json")
                    connection.setRequestProperty("User-Agent", "IngridStudentAndroid/$version")
                    if (previous.isNotEmpty()) connection.setRequestProperty("X-Version-Retry", previous)
                    connection.connect()
                    stage = "response"
                    val status = connection.responseCode
                    if (status != 200) throw HttpFailure(status)
                    val data = connection.inputStream.bufferedReader().use { it.readText() }
                    stage = "parse"
                    val json = JSONObject(data)
                    if (json.getLong("version_code") < 1 || json.getString("version_name").isBlank())
                        throw org.json.JSONException("Missing version")
                    return json
                } finally {
                    connection.disconnect()
                }
            } catch (e: Exception) {
                val tls = tlsFailure(e)
                previous = tls?.let { "tls_${it.name}" } ?: when (e) {
                    is HttpFailure -> "http_${e.status}"
                    is SocketTimeoutException -> "timeout_$stage"
                    is UnknownHostException -> "dns"
                    is org.json.JSONException -> "invalid_response"
                    else -> "network"
                }
                Log.w("IngridVersion", "version=$version attempt=$attempt stage=$stage sdk=${android.os.Build.VERSION.SDK_INT} error=$previous elapsedMs=${SystemClock.elapsedRealtime()-start}")
                if (attempt == 3 || tls != null ||
                    (e is HttpFailure && e.status < 500 && e.status !in listOf(408, 429))) throw e
                Thread.sleep(600L * attempt + Random.nextLong(500))
            }
        }
        error("No attempts")
    }

    fun message(e: Throwable?, online: Boolean): Int = tlsFailure(e)?.messageId ?: when {
        e is HttpFailure || e is org.json.JSONException -> R.string.version_server
        e is SocketTimeoutException && online -> R.string.version_timeout
        e is UnknownHostException && online -> R.string.version_dns
        !online -> R.string.update_check_failed
        else -> R.string.version_connection
    }
}
