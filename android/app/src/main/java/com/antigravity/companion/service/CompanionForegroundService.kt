package com.antigravity.companion.service

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.antigravity.companion.CompanionApp
import com.antigravity.companion.R
import com.antigravity.companion.model.ConnectionState
import com.antigravity.companion.model.HeartbeatSnapshot
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.model.WsEventFrame
import com.antigravity.companion.net.WebSocketClient
import com.antigravity.companion.net.WebSocketEventsListener
import com.antigravity.companion.ui.MainActivity
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

class CompanionForegroundService : Service(), WebSocketEventsListener {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private lateinit var app: CompanionApp
    private lateinit var webSocketClient: WebSocketClient
    private var monitorTickerJob: Job? = null
    private var networkCallbackRegistered = false

    private val connectivityCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            scope.launch {
                val cfg = app.preferencesStore.loadServerConfig()
                if (cfg.isConfigured) {
                    app.syncOnceWithServer()
                    webSocketClient.start(cfg)
                    updateForegroundNotification()
                }
            }
        }

        override fun onLost(network: Network) {
            scope.launch {
                val alert = app.connectionMonitor.evaluateStaleness(app.isPhoneNetworkOnline())
                app.handleLocalCategoryG(alert)
                app.publishConnectionSnapshot()
                updateForegroundNotification()
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        app = application as CompanionApp
        webSocketClient = WebSocketClient(this)
        registerNetworkCallback()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val channelId = app.channelManager.ensureForegroundServiceChannel()
        val notification = buildStatusNotification(channelId)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                FOREGROUND_NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(FOREGROUND_NOTIFICATION_ID, notification)
        }

        val action = intent?.action
        if (action == ACTION_STOP) {
            stopSelf()
            return START_NOT_STICKY
        }

        val cfg = app.preferencesStore.loadServerConfig()
        app.connectionMonitor.setConfigured(cfg.isConfigured)
        app.publishConnectionSnapshot()

        if (cfg.isConfigured) {
            scope.launch {
                app.syncOnceWithServer()
                updateForegroundNotification()
            }
            webSocketClient.start(cfg)
        } else {
            webSocketClient.stop()
        }

        startStaleTicker()
        return START_STICKY
    }

    override fun onDestroy() {
        monitorTickerJob?.cancel()
        webSocketClient.stop()
        unregisterNetworkCallback()
        scope.cancel()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onWsConnected() {
        scope.launch {
            app.connectionMonitor.onWebSocketConnected()
            app.publishConnectionSnapshot()
            app.syncOnceWithServer()
            updateForegroundNotification()
        }
    }

    override fun onWsFrame(frame: WsEventFrame) {
        scope.launch {
            when (frame.type) {
                "notification" -> {
                    val record = NotificationRecord.fromJson(frame.data)
                    if (record.notificationId.isNotBlank()) {
                        app.handleIncomingNotification(
                            record = record,
                            acknowledgeRemote = true,
                            fromServer = true
                        )
                    }
                }
                "heartbeat" -> {
                    val hb = HeartbeatSnapshot.fromJson(frame.data)
                    app.connectionMonitor.onHeartbeat(hb)
                    app.publishConnectionSnapshot()
                    updateForegroundNotification()
                }
                "state_snapshot" -> {
                    app.connectionMonitor.onStateSnapshotJson(frame.data)
                    app.publishConnectionSnapshot()
                    updateForegroundNotification()
                }
                "service_shutting_down" -> {
                    val reason = frame.data.optString("reason", "Monitoring service shutting down")
                    val alert = app.connectionMonitor.onServiceShuttingDown(reason)
                    app.handleLocalCategoryG(alert)
                    app.publishConnectionSnapshot()
                    updateForegroundNotification()
                }
            }
        }
    }

    override fun onWsDisconnected(isConnectionRefused: Boolean, reason: String) {
        scope.launch {
            val alert = app.connectionMonitor.onNetworkFailure(
                phoneNetworkOnline = app.isPhoneNetworkOnline(),
                isConnectionRefusedOr502 = isConnectionRefused,
                reason = reason
            )
            app.handleLocalCategoryG(alert)
            app.publishConnectionSnapshot()
            updateForegroundNotification()
        }
    }

    private fun startStaleTicker() {
        if (monitorTickerJob?.isActive == true) return
        monitorTickerJob = scope.launch {
            while (isActive) {
                delay(15_000L)
                val alert = app.connectionMonitor.evaluateStaleness(app.isPhoneNetworkOnline())
                app.handleLocalCategoryG(alert)
                app.publishConnectionSnapshot()
                updateForegroundNotification()
            }
        }
    }

    private fun updateForegroundNotification() {
        if (!app.notificationDispatcher.hasPostNotificationPermission()) return
        val channelId = app.channelManager.ensureForegroundServiceChannel()
        val notification = buildStatusNotification(channelId)
        try {
            NotificationManagerCompat.from(this).notify(FOREGROUND_NOTIFICATION_ID, notification)
        } catch (_: SecurityException) {
            // Ignored cleanly when POST_NOTIFICATIONS is revoked
        }
    }

    private fun buildStatusNotification(channelId: String): Notification {
        val snap = app.connectionMonitor.currentSnapshot()
        val stateText = when (snap.connectionState) {
            ConnectionState.CONNECTED -> getString(R.string.status_connected)
            ConnectionState.TEMPORARILY_UNREACHABLE -> getString(R.string.status_temporarily_unreachable)
            ConnectionState.MONITORING_SERVICE_OFFLINE -> getString(R.string.status_monitoring_offline)
            ConnectionState.UNKNOWN -> getString(R.string.status_unknown)
        }
        val text = "$stateText • Active: ${snap.activeConversations} • Attention: ${snap.attentionRequiredCount}"
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        return NotificationCompat.Builder(this, channelId)
            .setSmallIcon(R.drawable.ic_notification_status)
            .setContentTitle(getString(R.string.fg_notification_title))
            .setContentText(text)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(pi)
            .build()
    }

    private fun registerNetworkCallback() {
        if (networkCallbackRegistered) return
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val request = NetworkRequest.Builder()
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()
        try {
            cm.registerNetworkCallback(request, connectivityCallback)
            networkCallbackRegistered = true
        } catch (_: Exception) {
            // Safe fallback to periodic checks
        }
    }

    private fun unregisterNetworkCallback() {
        if (!networkCallbackRegistered) return
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        try {
            cm.unregisterNetworkCallback(connectivityCallback)
        } catch (_: Exception) {
            // Ignore
        } finally {
            networkCallbackRegistered = false
        }
    }

    companion object {
        const val FOREGROUND_NOTIFICATION_ID = 1001
        const val ACTION_START_OR_RECONFIGURE = "com.antigravity.companion.START_OR_RECONFIGURE"
        const val ACTION_STOP = "com.antigravity.companion.STOP"

        fun startOrReconfigure(context: Context) {
            val intent = Intent(context, CompanionForegroundService::class.java).apply {
                action = ACTION_START_OR_RECONFIGURE
            }
            ContextCompat.startForegroundService(context, intent)
        }
    }
}
