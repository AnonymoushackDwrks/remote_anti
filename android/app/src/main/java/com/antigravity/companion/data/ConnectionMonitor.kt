package com.antigravity.companion.data

import com.antigravity.companion.model.CompatibilitySummary
import com.antigravity.companion.model.ConnectionState
import com.antigravity.companion.model.HeartbeatSnapshot
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.NotificationMetadata
import com.antigravity.companion.model.NotificationPriority
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.model.ServiceStatusSnapshot
import org.json.JSONObject
import java.time.Instant
import java.util.UUID

data class ConnectionSnapshot(
    val connectionState: ConnectionState = ConnectionState.UNKNOWN,
    val lastSeenMs: Long? = null,
    val monitoringServiceStatus: String = "unknown",
    val compatibility: CompatibilitySummary = CompatibilitySummary(),
    val activeConversations: Int = 0,
    val attentionRequiredCount: Int = 0,
    val statusDetail: String = "Not paired yet"
)

class ConnectionMonitor(
    private val staleSec: Long = 45L,
    private val offlineSec: Long = 180L,
    private val connectionLostDebounceSec: Long = 30L,
    private val clockMs: () -> Long = { System.currentTimeMillis() }
) {
    private var isConfigured: Boolean = false
    private var snapshot = ConnectionSnapshot()
    private var disconnectedSinceMs: Long? = null
    private var categoryGEmittedForEpisode: Boolean = false

    @Synchronized
    fun setConfigured(configured: Boolean) {
        isConfigured = configured
        if (!configured) {
            disconnectedSinceMs = null
            categoryGEmittedForEpisode = false
            snapshot = ConnectionSnapshot(
                connectionState = ConnectionState.UNKNOWN,
                statusDetail = "Not paired or server URL missing"
            )
        }
    }

    @Synchronized
    fun currentSnapshot(): ConnectionSnapshot = snapshot

    @Synchronized
    fun onHeartbeat(hb: HeartbeatSnapshot) {
        val now = clockMs()
        val isOk = hb.serviceStatus.equals("ok", ignoreCase = true)
        val newState = if (isOk) {
            ConnectionState.CONNECTED
        } else {
            ConnectionState.MONITORING_SERVICE_OFFLINE
        }
        if (newState == ConnectionState.CONNECTED) {
            disconnectedSinceMs = null
            categoryGEmittedForEpisode = false
        } else if (disconnectedSinceMs == null) {
            disconnectedSinceMs = now
        }
        snapshot = snapshot.copy(
            connectionState = newState,
            lastSeenMs = now,
            monitoringServiceStatus = hb.serviceStatus,
            compatibility = snapshot.compatibility.copy(overallStatus = hb.compatibilityStatus),
            activeConversations = hb.activeConversations,
            attentionRequiredCount = hb.attentionRequiredCount,
            statusDetail = if (isOk) "Live connection healthy" else "Service reported ${hb.serviceStatus}"
        )
    }

    @Synchronized
    fun onServiceStatus(status: ServiceStatusSnapshot) {
        val now = clockMs()
        val isOk = status.serviceStatus.equals("ok", ignoreCase = true)
        val newState = if (isOk) {
            ConnectionState.CONNECTED
        } else {
            ConnectionState.MONITORING_SERVICE_OFFLINE
        }
        if (newState == ConnectionState.CONNECTED) {
            disconnectedSinceMs = null
            categoryGEmittedForEpisode = false
        } else if (disconnectedSinceMs == null) {
            disconnectedSinceMs = now
        }
        snapshot = ConnectionSnapshot(
            connectionState = newState,
            lastSeenMs = now,
            monitoringServiceStatus = status.serviceStatus,
            compatibility = status.compatibility,
            activeConversations = status.activeCount,
            attentionRequiredCount = status.attentionRequiredCount,
            statusDetail = if (isOk) "Live connection healthy" else "Service reported ${status.serviceStatus}"
        )
    }

    @Synchronized
    fun onStateSnapshotJson(json: JSONObject) {
        val fallbackStatus = if (
            snapshot.monitoringServiceStatus.equals("unknown", ignoreCase = true) ||
            snapshot.monitoringServiceStatus.equals("offline", ignoreCase = true)
        ) {
            "ok"
        } else {
            snapshot.monitoringServiceStatus
        }
        val fallback = ServiceStatusSnapshot(
            serviceStatus = fallbackStatus,
            compatibility = snapshot.compatibility,
            activeCount = snapshot.activeConversations,
            attentionRequiredCount = snapshot.attentionRequiredCount,
            serverTime = ""
        )
        onServiceStatus(ServiceStatusSnapshot.fromJson(json, fallback = fallback))
    }

    @Synchronized
    fun onWebSocketConnected() {
        val now = clockMs()
        disconnectedSinceMs = null
        categoryGEmittedForEpisode = false
        val nextServiceStatus = if (
            snapshot.monitoringServiceStatus.equals("unknown", ignoreCase = true) ||
            snapshot.monitoringServiceStatus.equals("offline", ignoreCase = true)
        ) {
            "ok"
        } else {
            snapshot.monitoringServiceStatus
        }
        snapshot = snapshot.copy(
            connectionState = ConnectionState.CONNECTED,
            lastSeenMs = now,
            monitoringServiceStatus = nextServiceStatus,
            statusDetail = "WebSocket connected"
        )
    }

    @Synchronized
    fun onServiceShuttingDown(reason: String = "Monitoring service shutting down"): NotificationRecord? {
        if (!isConfigured) return null
        val now = clockMs()
        if (disconnectedSinceMs == null) {
            disconnectedSinceMs = now
        }
        snapshot = snapshot.copy(
            connectionState = ConnectionState.MONITORING_SERVICE_OFFLINE,
            monitoringServiceStatus = "offline",
            statusDetail = reason
        )
        return maybeBuildCategoryGAlert(now, ConnectionState.MONITORING_SERVICE_OFFLINE, reason)
    }

    @Synchronized
    fun onNetworkFailure(
        phoneNetworkOnline: Boolean,
        isConnectionRefusedOr502: Boolean,
        reason: String
    ): NotificationRecord? {
        if (!isConfigured) {
            snapshot = snapshot.copy(
                connectionState = ConnectionState.UNKNOWN,
                statusDetail = "Not paired yet"
            )
            return null
        }
        val now = clockMs()
        if (disconnectedSinceMs == null) {
            disconnectedSinceMs = now
        }
        val newState = when {
            !phoneNetworkOnline -> ConnectionState.TEMPORARILY_UNREACHABLE
            isConnectionRefusedOr502 -> ConnectionState.MONITORING_SERVICE_OFFLINE
            snapshot.lastSeenMs != null && (now - snapshot.lastSeenMs!!) > offlineSec * 1000L ->
                ConnectionState.MONITORING_SERVICE_OFFLINE
            else -> ConnectionState.TEMPORARILY_UNREACHABLE
        }
        val svcStatus = if (newState == ConnectionState.MONITORING_SERVICE_OFFLINE) {
            "offline"
        } else {
            snapshot.monitoringServiceStatus
        }
        snapshot = snapshot.copy(
            connectionState = newState,
            monitoringServiceStatus = svcStatus,
            statusDetail = reason
        )
        return maybeBuildCategoryGAlert(now, newState, reason)
    }

    @Synchronized
    fun evaluateStaleness(phoneNetworkOnline: Boolean): NotificationRecord? {
        if (!isConfigured) {
            snapshot = snapshot.copy(connectionState = ConnectionState.UNKNOWN)
            return null
        }
        val now = clockMs()
        val lastSeen = snapshot.lastSeenMs
        if (lastSeen == null) {
            if (!phoneNetworkOnline) {
                if (disconnectedSinceMs == null) disconnectedSinceMs = now
                snapshot = snapshot.copy(
                    connectionState = ConnectionState.TEMPORARILY_UNREACHABLE,
                    statusDetail = "Phone network offline"
                )
                return maybeBuildCategoryGAlert(
                    now,
                    ConnectionState.TEMPORARILY_UNREACHABLE,
                    "Phone network offline"
                )
            }
            return null
        }

        val elapsedMs = (now - lastSeen).coerceAtLeast(0L)
        if (elapsedMs <= staleSec * 1000L && phoneNetworkOnline &&
            snapshot.monitoringServiceStatus.equals("ok", ignoreCase = true)
        ) {
            return null
        }

        if (elapsedMs > staleSec * 1000L || !phoneNetworkOnline) {
            if (disconnectedSinceMs == null) {
                disconnectedSinceMs = now
            }
            val newState = when {
                !phoneNetworkOnline -> ConnectionState.TEMPORARILY_UNREACHABLE
                elapsedMs > offlineSec * 1000L -> ConnectionState.MONITORING_SERVICE_OFFLINE
                else -> ConnectionState.TEMPORARILY_UNREACHABLE
            }
            val svcStatus = if (newState == ConnectionState.MONITORING_SERVICE_OFFLINE) {
                "offline"
            } else {
                snapshot.monitoringServiceStatus
            }
            val detail = if (!phoneNetworkOnline) {
                "Phone network offline"
            } else {
                "No heartbeat for ${elapsedMs / 1000L}s"
            }
            snapshot = snapshot.copy(
                connectionState = newState,
                monitoringServiceStatus = svcStatus,
                statusDetail = detail
            )
            return maybeBuildCategoryGAlert(now, newState, detail)
        }

        return null
    }

    private fun maybeBuildCategoryGAlert(
        nowMs: Long,
        state: ConnectionState,
        detail: String
    ): NotificationRecord? {
        if (categoryGEmittedForEpisode) return null
        val since = disconnectedSinceMs ?: nowMs
        if ((nowMs - since) < connectionLostDebounceSec * 1000L) {
            return null
        }
        categoryGEmittedForEpisode = true
        val title = if (state == ConnectionState.MONITORING_SERVICE_OFFLINE) {
            "Monitoring service offline"
        } else {
            "Laptop temporarily unreachable"
        }
        return NotificationRecord(
            notificationId = "local-catg-${UUID.randomUUID()}",
            dedupKey = "connection_lost:${state.wireValue}:$since",
            category = NotificationCategory.CONNECTION_LOST,
            priority = NotificationPriority.DEFAULT,
            workspaceName = "Antigravity Laptop",
            conversationTitle = title,
            shortDescription = detail.take(160),
            timestamp = Instant.ofEpochMilli(nowMs).toString(),
            executionDurationSec = null,
            conversationId = "local-connection-monitor",
            metadata = NotificationMetadata(
                state = state.wireValue,
                confidence = "confirmed"
            )
        )
    }
}
