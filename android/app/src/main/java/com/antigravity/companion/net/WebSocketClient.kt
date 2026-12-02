package com.antigravity.companion.net

import android.os.Handler
import android.os.Looper
import com.antigravity.companion.model.ServerConfig
import com.antigravity.companion.model.WsEventFrame
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.net.ConnectException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

interface WebSocketEventsListener {
    fun onWsConnected()
    fun onWsFrame(frame: WsEventFrame)
    fun onWsDisconnected(isConnectionRefused: Boolean, reason: String)
}

class WebSocketClient(
    private val listener: WebSocketEventsListener
) {
    private val reconnectDelaysSec = longArrayOf(2L, 5L, 15L, 30L, 60L)
    private val mainHandler = Handler(Looper.getMainLooper())
    private val shouldRun = AtomicBoolean(false)
    private val attemptCount = AtomicInteger(0)

    @Volatile
    private var currentConfig: ServerConfig? = null

    @Volatile
    private var activeSocket: WebSocket? = null

    @Volatile
    private var cachedPinnedClient: Pair<String, OkHttpClient>? = null

    private fun buildClient(certSha256: String): OkHttpClient {
        val normalizedPin = TlsPinning.normalizeSha256(certSha256)
        if (normalizedPin.isEmpty()) {
            return defaultWsClient
        }
        val cached = cachedPinnedClient
        if (cached != null && cached.first == normalizedPin) {
            return cached.second
        }
        val builder = defaultWsClient.newBuilder()
        TlsPinning.applyTlsPinning(builder, normalizedPin)
        return builder.build().also { built ->
            cachedPinnedClient = normalizedPin to built
        }
    }

    companion object {
        private val defaultWsClient: OkHttpClient = ApiClient.sharedBaseClient.newBuilder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .pingInterval(20, TimeUnit.SECONDS)
            .build()
    }

    private val reconnectRunnable = Runnable {
        if (shouldRun.get()) {
            openSocket()
        }
    }

    fun start(config: ServerConfig) {
        currentConfig = config
        shouldRun.set(true)
        attemptCount.set(0)
        mainHandler.removeCallbacks(reconnectRunnable)
        activeSocket?.close(1000, "Reconfiguring")
        activeSocket = null
        openSocket()
    }

    fun stop() {
        shouldRun.set(false)
        mainHandler.removeCallbacks(reconnectRunnable)
        activeSocket?.close(1000, "Service stopped")
        activeSocket = null
    }

    private fun openSocket() {
        val cfg = currentConfig ?: return
        if (!cfg.isConfigured) return
        val wsUrl = AuthSigner.toWebSocketUrl(cfg.normalizedBaseUrl())
        if (!AuthSigner.isTransportAllowed(wsUrl)) {
            listener.onWsDisconnected(false, "Insecure ws:// blocked for non-private host")
            return
        }

        val okClient = try {
            buildClient(cfg.certSha256)
        } catch (e: Exception) {
            listener.onWsDisconnected(false, e.message ?: "Invalid TLS configuration")
            return
        }

        val reqBuilder = Request.Builder().url(wsUrl)
        val headers = AuthSigner.signWebSocketUpgradeHeaders(
            authToken = cfg.authToken,
            hmacSecret = cfg.hmacSecret
        )
        headers.forEach { (k, v) -> reqBuilder.header(k, v) }

        activeSocket = okClient.newWebSocket(reqBuilder.build(), object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                attemptCount.set(0)
                listener.onWsConnected()
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                val frame = WsEventFrame.parse(text) ?: return
                listener.onWsFrame(frame)
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (activeSocket === webSocket) activeSocket = null
                listener.onWsDisconnected(false, reason.ifBlank { "WebSocket closed ($code)" })
                scheduleReconnect()
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                if (activeSocket === webSocket) activeSocket = null
                val refused = t is ConnectException ||
                    (response != null && (response.code == 502 || response.code == 503))
                val msg = t.message ?: response?.message ?: "WebSocket failure"
                listener.onWsDisconnected(refused, msg)
                scheduleReconnect()
            }
        })
    }

    private fun scheduleReconnect() {
        if (!shouldRun.get()) return
        val idx = attemptCount.getAndIncrement().coerceAtMost(reconnectDelaysSec.lastIndex)
        val delayMs = reconnectDelaysSec[idx] * 1000L
        mainHandler.removeCallbacks(reconnectRunnable)
        mainHandler.postDelayed(reconnectRunnable, delayMs)
    }
}
