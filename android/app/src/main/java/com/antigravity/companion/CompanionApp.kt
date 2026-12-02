package com.antigravity.companion

import android.app.Application
import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import com.antigravity.companion.data.ConnectionMonitor
import com.antigravity.companion.data.ConnectionSnapshot
import com.antigravity.companion.data.NotificationRepository
import com.antigravity.companion.data.PreferencesStore
import com.antigravity.companion.data.SqliteNotificationHistoryStore
import com.antigravity.companion.model.AppPreferences
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.model.ServerConfig
import com.antigravity.companion.net.ApiClient
import com.antigravity.companion.net.ApiResult
import com.antigravity.companion.notify.ChannelManager
import com.antigravity.companion.notify.NotificationDispatcher
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.time.Instant

class CompanionApp : Application() {

    lateinit var preferencesStore: PreferencesStore
        private set

    lateinit var notificationRepository: NotificationRepository
        private set

    lateinit var connectionMonitor: ConnectionMonitor
        private set

    lateinit var channelManager: ChannelManager
        private set

    lateinit var notificationDispatcher: NotificationDispatcher
        private set

    lateinit var apiClient: ApiClient
        private set

    private val _connectionState = MutableStateFlow(ConnectionSnapshot())
    val connectionState: StateFlow<ConnectionSnapshot> = _connectionState.asStateFlow()

    private val _notifications = MutableStateFlow<List<NotificationRecord>>(emptyList())
    val notifications: StateFlow<List<NotificationRecord>> = _notifications.asStateFlow()

    private val _appPreferences = MutableStateFlow(AppPreferences())
    val appPreferences: StateFlow<AppPreferences> = _appPreferences.asStateFlow()

    override fun onCreate() {
        super.onCreate()
        preferencesStore = PreferencesStore(this)
        notificationRepository = NotificationRepository(SqliteNotificationHistoryStore(this))
        connectionMonitor = ConnectionMonitor()
        channelManager = ChannelManager(this)
        notificationDispatcher = NotificationDispatcher(this, channelManager)
        apiClient = ApiClient()

        val serverCfg = preferencesStore.loadServerConfig()
        connectionMonitor.setConfigured(serverCfg.isConfigured)
        val prefs = preferencesStore.loadAppPreferences()
        channelManager.ensureAllCategoryChannels(prefs)

        _appPreferences.value = prefs
        _connectionState.value = connectionMonitor.currentSnapshot()
        _notifications.value = notificationRepository.getHistory(500)
    }

    fun updateServerConfig(config: ServerConfig) {
        preferencesStore.saveServerConfig(config)
        connectionMonitor.setConfigured(config.isConfigured)
        publishConnectionSnapshot()
    }

    fun updateAppPreferences(prefs: AppPreferences) {
        preferencesStore.saveAppPreferences(prefs)
        _appPreferences.value = prefs
    }

    fun publishConnectionSnapshot() {
        _connectionState.value = connectionMonitor.currentSnapshot()
    }

    fun publishHistory() {
        _notifications.value = notificationRepository.getHistory(500)
    }

    fun handleIncomingNotification(
        record: NotificationRecord,
        acknowledgeRemote: Boolean = true,
        fromServer: Boolean = true
    ) {
        val inserted = notificationRepository.ingestLivePush(record)
        if (inserted) {
            notificationDispatcher.dispatch(_appPreferences.value, record)
            publishHistory()
        }
        if (fromServer && record.timestamp.isNotBlank()) {
            advanceNotificationCursor(record.timestamp)
        }
        if (acknowledgeRemote) {
            val cfg = preferencesStore.loadServerConfig()
            if (cfg.isConfigured) {
                val res = apiClient.ackNotification(cfg, record.notificationId)
                if (res is ApiResult.Success) {
                    notificationRepository.markAcknowledged(record.notificationId)
                    publishHistory()
                }
            }
        }
    }

    fun handleLocalCategoryG(alert: NotificationRecord?) {
        if (alert == null) return
        if (notificationRepository.ingestLivePush(alert)) {
            notificationDispatcher.dispatch(_appPreferences.value, alert)
            publishHistory()
        }
    }

    @Synchronized
    private fun advanceNotificationCursor(timestamp: String) {
        if (timestamp.isBlank()) return
        val current = preferencesStore.getLastNotificationCursor()
        if (current == null || isTimestampNewer(timestamp, current)) {
            preferencesStore.setLastNotificationCursor(timestamp)
        }
    }

    private fun isTimestampNewer(candidate: String, current: String): Boolean {
        return try {
            Instant.parse(candidate).isAfter(Instant.parse(current))
        } catch (_: Exception) {
            candidate > current
        }
    }

    fun syncOnceWithServer(): Boolean {
        val cfg = preferencesStore.loadServerConfig()
        connectionMonitor.setConfigured(cfg.isConfigured)
        if (!cfg.isConfigured) {
            publishConnectionSnapshot()
            return false
        }

        val online = isPhoneNetworkOnline()
        when (val statusRes = apiClient.getStatus(cfg)) {
            is ApiResult.Success -> {
                connectionMonitor.onServiceStatus(statusRes.data)
                publishConnectionSnapshot()
            }
            is ApiResult.Failure -> {
                val alert = connectionMonitor.onNetworkFailure(
                    phoneNetworkOnline = online,
                    isConnectionRefusedOr502 = statusRes.isConnectionRefused,
                    reason = statusRes.message
                )
                handleLocalCategoryG(alert)
                publishConnectionSnapshot()
                return false
            }
        }

        val since = preferencesStore.getLastNotificationCursor()
        when (val notifRes = apiClient.getNotifications(cfg, since = since, limit = 100)) {
            is ApiResult.Success -> {
                val newItems = notificationRepository.ingestCatchUp(notifRes.data)
                val prefs = _appPreferences.value
                for (item in newItems) {
                    notificationDispatcher.dispatch(prefs, item)
                    apiClient.ackNotification(cfg, item.notificationId)
                    notificationRepository.markAcknowledged(item.notificationId)
                }
                for (item in notifRes.data) {
                    advanceNotificationCursor(item.timestamp)
                }
                if (newItems.isNotEmpty()) {
                    publishHistory()
                }
            }
            is ApiResult.Failure -> {
                // Status already succeeded; keep status snapshot intact
            }
        }
        return true
    }

    fun isPhoneNetworkOnline(): Boolean {
        val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val network = cm.activeNetwork ?: return false
        val caps = cm.getNetworkCapabilities(network) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }
}
