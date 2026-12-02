package com.antigravity.companion.net

import com.antigravity.companion.model.AppPreferences
import com.antigravity.companion.model.HealthResponse
import com.antigravity.companion.model.HeartbeatSnapshot
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.model.ServerConfig
import com.antigravity.companion.model.ServiceStatusSnapshot
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.net.ConnectException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import java.nio.charset.StandardCharsets
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException

sealed class ApiResult<out T> {
    data class Success<T>(val data: T) : ApiResult<T>()
    data class Failure(
        val message: String,
        val httpCode: Int? = null,
        val isConnectionRefused: Boolean = false,
        val isTimeoutOrNetwork: Boolean = false,
        val isTlsError: Boolean = false
    ) : ApiResult<Nothing>()
}

class ApiClient(private val clockSec: () -> Long = { System.currentTimeMillis() / 1000L }) {

    private val jsonMediaType = "application/json; charset=utf-8".toMediaType()

    @Volatile
    private var cachedPinnedClient: Pair<String, OkHttpClient>? = null

    private fun buildClient(config: ServerConfig): OkHttpClient {
        val normalizedPin = TlsPinning.normalizeSha256(config.certSha256)
        if (normalizedPin.isEmpty()) {
            return defaultHttpClient
        }
        val cached = cachedPinnedClient
        if (cached != null && cached.first == normalizedPin) {
            return cached.second
        }
        val builder = defaultHttpClient.newBuilder()
        TlsPinning.applyTlsPinning(builder, normalizedPin)
        return builder.build().also { built ->
            cachedPinnedClient = normalizedPin to built
        }
    }

    companion object {
        internal val sharedBaseClient: OkHttpClient = OkHttpClient()

        private val defaultHttpClient: OkHttpClient = sharedBaseClient.newBuilder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .build()
    }

    fun getHealth(config: ServerConfig): ApiResult<HealthResponse> {
        return executeGet(config, "/api/v1/health", authenticated = false) { body ->
            HealthResponse.fromJson(JSONObject(body))
        }
    }

    fun getStatus(config: ServerConfig): ApiResult<ServiceStatusSnapshot> {
        return executeGet(config, "/api/v1/status", authenticated = true) { body ->
            ServiceStatusSnapshot.fromJson(JSONObject(body))
        }
    }

    fun getHeartbeat(config: ServerConfig): ApiResult<HeartbeatSnapshot> {
        return executeGet(config, "/api/v1/heartbeat", authenticated = true) { body ->
            HeartbeatSnapshot.fromJson(JSONObject(body))
        }
    }

    fun getNotifications(
        config: ServerConfig,
        since: String? = null,
        limit: Int = 100
    ): ApiResult<List<NotificationRecord>> {
        val query = mutableMapOf("limit" to limit.coerceIn(1, 500).toString())
        if (!since.isNullOrBlank()) {
            query["since"] = since
        }
        return executeGet(config, "/api/v1/notifications", authenticated = true, queryParams = query) { body ->
            val trimmed = body.trim()
            if (trimmed.startsWith("[")) {
                NotificationRecord.listFromJsonArray(JSONArray(trimmed))
            } else {
                val obj = JSONObject(trimmed)
                val arr = obj.optJSONArray("notifications") ?: obj.optJSONArray("items")
                NotificationRecord.listFromJsonArray(arr)
            }
        }
    }

    fun ackNotification(config: ServerConfig, notificationId: String): ApiResult<Boolean> {
        val path = "/api/v1/notifications/$notificationId/ack"
        val payload = JSONObject().apply {
            put("device_name", config.deviceName)
        }.toString()
        return executeWithBody(config, "POST", path, payload) { true }
    }

    fun getPreferences(config: ServerConfig): ApiResult<AppPreferences> {
        return executeGet(config, "/api/v1/preferences", authenticated = true) { body ->
            AppPreferences.fromJson(JSONObject(body))
        }
    }

    fun putPreferences(config: ServerConfig, prefs: AppPreferences): ApiResult<AppPreferences> {
        val body = prefs.toRemoteSyncJson().toString()
        return executeWithBody(config, "PUT", "/api/v1/preferences", body) { respBody ->
            if (respBody.isBlank()) prefs else AppPreferences.fromJson(JSONObject(respBody))
        }
    }

    private fun <T> executeGet(
        config: ServerConfig,
        path: String,
        authenticated: Boolean,
        queryParams: Map<String, String> = emptyMap(),
        parser: (String) -> T
    ): ApiResult<T> {
        if (config.serverUrl.isBlank()) {
            return ApiResult.Failure("Server URL is not configured")
        }
        val base = config.normalizedBaseUrl()
        if (!AuthSigner.isTransportAllowed(base)) {
            return ApiResult.Failure("Cleartext HTTP is only allowed for loopback, LAN, or Tailscale hosts")
        }
        val httpUrlBuilder = (base + path).toHttpUrlOrNull()?.newBuilder()
            ?: return ApiResult.Failure("Invalid server URL: $base")
        for ((k, v) in queryParams) {
            httpUrlBuilder.addQueryParameter(k, v)
        }
        val httpUrl = httpUrlBuilder.build()

        val reqBuilder = Request.Builder().url(httpUrl).get()
        if (authenticated) {
            if (!config.isConfigured) {
                return ApiResult.Failure("Auth token and HMAC secret are required")
            }
            val headers = AuthSigner.signHeaders(
                authToken = config.authToken,
                hmacSecret = config.hmacSecret,
                method = "GET",
                path = httpUrl.encodedPath,
                body = ByteArray(0),
                timestampSec = clockSec()
            )
            headers.forEach { (k, v) -> reqBuilder.header(k, v) }
        }
        return executeCall(config, reqBuilder.build(), parser)
    }

    private fun <T> executeWithBody(
        config: ServerConfig,
        method: String,
        path: String,
        jsonBody: String,
        parser: (String) -> T
    ): ApiResult<T> {
        if (!config.isConfigured) {
            return ApiResult.Failure("Server pairing is incomplete")
        }
        val base = config.normalizedBaseUrl()
        if (!AuthSigner.isTransportAllowed(base)) {
            return ApiResult.Failure("Cleartext HTTP is only allowed for loopback, LAN, or Tailscale hosts")
        }
        val httpUrl = (base + path).toHttpUrlOrNull()
            ?: return ApiResult.Failure("Invalid server URL: $base")
        val bodyBytes = jsonBody.toByteArray(StandardCharsets.UTF_8)
        val headers = AuthSigner.signHeaders(
            authToken = config.authToken,
            hmacSecret = config.hmacSecret,
            method = method,
            path = httpUrl.encodedPath,
            body = bodyBytes,
            timestampSec = clockSec()
        )
        val reqBuilder = Request.Builder()
            .url(httpUrl)
            .method(method, bodyBytes.toRequestBody(jsonMediaType))
        headers.forEach { (k, v) -> reqBuilder.header(k, v) }
        return executeCall(config, reqBuilder.build(), parser)
    }

    private fun <T> executeCall(
        config: ServerConfig,
        request: Request,
        parser: (String) -> T
    ): ApiResult<T> {
        return try {
            val client = buildClient(config)
            client.newCall(request).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    val offlineHttp = resp.code == 502 || resp.code == 503
                    return ApiResult.Failure(
                        message = "HTTP ${resp.code}: ${raw.take(200)}",
                        httpCode = resp.code,
                        isConnectionRefused = offlineHttp
                    )
                }
                ApiResult.Success(parser(raw))
            }
        } catch (e: ConnectException) {
            ApiResult.Failure(
                message = e.message ?: "Connection refused",
                isConnectionRefused = true
            )
        } catch (e: SocketTimeoutException) {
            ApiResult.Failure(
                message = e.message ?: "Request timed out",
                isTimeoutOrNetwork = true
            )
        } catch (e: UnknownHostException) {
            ApiResult.Failure(
                message = e.message ?: "Host unreachable",
                isTimeoutOrNetwork = true
            )
        } catch (e: SSLException) {
            ApiResult.Failure(
                message = e.message ?: "TLS verification failed",
                isTlsError = true
            )
        } catch (e: IOException) {
            ApiResult.Failure(
                message = e.message ?: "Network I/O error",
                isTimeoutOrNetwork = true
            )
        } catch (e: Exception) {
            ApiResult.Failure(message = e.message ?: "Unexpected error")
        }
    }
}
