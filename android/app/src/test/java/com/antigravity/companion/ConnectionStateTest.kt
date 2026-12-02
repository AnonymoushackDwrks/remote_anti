package com.antigravity.companion

import com.antigravity.companion.data.ConnectionMonitor
import com.antigravity.companion.model.CompatibilitySummary
import com.antigravity.companion.model.ConnectionState
import com.antigravity.companion.model.HeartbeatSnapshot
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.ServiceStatusSnapshot
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class ConnectionStateTest {

    @Test
    fun `unconfigured monitor remains unknown`() {
        var nowMs = 1_000_000L
        val monitor = ConnectionMonitor(clockMs = { nowMs })
        monitor.setConfigured(false)

        assertEquals(ConnectionState.UNKNOWN, monitor.currentSnapshot().connectionState)
        assertNull(monitor.evaluateStaleness(phoneNetworkOnline = false))
        assertEquals(ConnectionState.UNKNOWN, monitor.currentSnapshot().connectionState)
    }

    @Test
    fun `transitions across connected, temporarily_unreachable, monitoring_service_offline and back`() {
        var nowMs = 1_000_000L
        val monitor = ConnectionMonitor(
            staleSec = 45L,
            offlineSec = 180L,
            connectionLostDebounceSec = 30L,
            clockMs = { nowMs }
        )
        monitor.setConfigured(true)

        monitor.onHeartbeat(
            HeartbeatSnapshot(
                serverTime = "2026-12-02T10:00:00Z",
                uptimeSec = 100.0,
                activeConversations = 2,
                attentionRequiredCount = 1,
                compatibilityStatus = "compatible",
                sequence = 1L,
                serviceStatus = "ok"
            )
        )
        assertEquals(ConnectionState.CONNECTED, monitor.currentSnapshot().connectionState)
        assertEquals(2, monitor.currentSnapshot().activeConversations)
        assertEquals(1, monitor.currentSnapshot().attentionRequiredCount)

        // Advance 46s (> staleSec=45s) -> temporarily_unreachable, debounce not yet elapsed
        nowMs += 46_000L
        assertNull(monitor.evaluateStaleness(phoneNetworkOnline = true))
        assertEquals(ConnectionState.TEMPORARILY_UNREACHABLE, monitor.currentSnapshot().connectionState)

        // Advance 31s more (> 30s debounce) -> emits Category G once
        nowMs += 31_000L
        val alert1 = monitor.evaluateStaleness(phoneNetworkOnline = true)
        assertNotNull(alert1)
        assertEquals(NotificationCategory.CONNECTION_LOST, alert1!!.category)

        // Advance past 180s -> transitions to monitoring_service_offline, no duplicate Category G
        nowMs += 120_000L
        val alert2 = monitor.evaluateStaleness(phoneNetworkOnline = true)
        assertNull(alert2)
        assertEquals(ConnectionState.MONITORING_SERVICE_OFFLINE, monitor.currentSnapshot().connectionState)

        // Reconnect resets episode so a subsequent outage can alert again
        monitor.onWebSocketConnected()
        assertEquals(ConnectionState.CONNECTED, monitor.currentSnapshot().connectionState)
    }

    @Test
    fun `explicit service_shutting_down marks monitoring_service_offline`() {
        var nowMs = 2_000_000L
        val monitor = ConnectionMonitor(
            connectionLostDebounceSec = 0L,
            clockMs = { nowMs }
        )
        monitor.setConfigured(true)
        monitor.onWebSocketConnected()

        val alert = monitor.onServiceShuttingDown("Planned shutdown")
        assertEquals(ConnectionState.MONITORING_SERVICE_OFFLINE, monitor.currentSnapshot().connectionState)
        assertNotNull(alert)
        assertEquals(NotificationCategory.CONNECTION_LOST, alert!!.category)
    }

    @Test
    fun `connection refused while phone online marks monitoring_service_offline`() {
        var nowMs = 3_000_000L
        val monitor = ConnectionMonitor(
            connectionLostDebounceSec = 30L,
            clockMs = { nowMs }
        )
        monitor.setConfigured(true)
        monitor.onWebSocketConnected()

        // First refusal starts debounce timer
        assertNull(monitor.onNetworkFailure(phoneNetworkOnline = true, isConnectionRefusedOr502 = true, reason = "ECONNREFUSED"))
        assertEquals(ConnectionState.MONITORING_SERVICE_OFFLINE, monitor.currentSnapshot().connectionState)

        nowMs += 31_000L
        val alert = monitor.onNetworkFailure(phoneNetworkOnline = true, isConnectionRefusedOr502 = true, reason = "ECONNREFUSED")
        assertNotNull(alert)
        assertEquals(NotificationCategory.CONNECTION_LOST, alert!!.category)
    }

    @Test
    fun `onWebSocketConnected resets monitoringServiceStatus from offline to ok`() {
        var nowMs = 4_000_000L
        val monitor = ConnectionMonitor(clockMs = { nowMs })
        monitor.setConfigured(true)
        monitor.onServiceStatus(
            ServiceStatusSnapshot(
                serviceStatus = "ok",
                compatibility = CompatibilitySummary(overallStatus = "compatible"),
                activeCount = 1,
                attentionRequiredCount = 0,
                serverTime = "2026-12-02T10:00:00Z"
            )
        )

        monitor.onServiceShuttingDown("Restarting")
        assertEquals(ConnectionState.MONITORING_SERVICE_OFFLINE, monitor.currentSnapshot().connectionState)
        assertEquals("offline", monitor.currentSnapshot().monitoringServiceStatus)

        nowMs += 5_000L
        monitor.onWebSocketConnected()
        assertEquals(ConnectionState.CONNECTED, monitor.currentSnapshot().connectionState)
        assertEquals("ok", monitor.currentSnapshot().monitoringServiceStatus)

        // Also verify recovery after connection-refused offline state
        monitor.onNetworkFailure(phoneNetworkOnline = true, isConnectionRefusedOr502 = true, reason = "ECONNREFUSED")
        assertEquals("offline", monitor.currentSnapshot().monitoringServiceStatus)

        nowMs += 5_000L
        monitor.onWebSocketConnected()
        assertEquals(ConnectionState.CONNECTED, monitor.currentSnapshot().connectionState)
        assertEquals("ok", monitor.currentSnapshot().monitoringServiceStatus)
    }

    @Test
    fun `service status snapshot reads compatibility object or compatibility_status and preserves fallback on partial updates`() {
        val withCompatString = ServiceStatusSnapshot.fromJson(
            JSONObject(
                """
                {
                  "service_status": "ok",
                  "compatibility_status": "degraded",
                  "active_count": 3,
                  "attention_required_count": 2,
                  "server_time": "2026-12-02T10:05:00Z"
                }
                """.trimIndent()
            )
        )
        assertEquals("ok", withCompatString.serviceStatus)
        assertEquals("degraded", withCompatString.compatibility.overallStatus)
        assertEquals(3, withCompatString.activeCount)
        assertEquals(2, withCompatString.attentionRequiredCount)

        val prior = ServiceStatusSnapshot(
            serviceStatus = "ok",
            compatibility = CompatibilitySummary(
                overallStatus = "degraded",
                warnings = listOf("Schema column missing")
            ),
            activeCount = 4,
            attentionRequiredCount = 1,
            serverTime = "2026-12-02T10:00:00Z"
        )
        val partialSnapshot = ServiceStatusSnapshot.fromJson(
            JSONObject("""{"event_type":"state_changed"}"""),
            fallback = prior
        )
        assertEquals("ok", partialSnapshot.serviceStatus)
        assertEquals("degraded", partialSnapshot.compatibility.overallStatus)
        assertEquals(listOf("Schema column missing"), partialSnapshot.compatibility.warnings)
        assertEquals(4, partialSnapshot.activeCount)
        assertEquals(1, partialSnapshot.attentionRequiredCount)

        // Verify ConnectionMonitor.onStateSnapshotJson preserves counts & compatibility on partial WS frame
        val monitor = ConnectionMonitor(clockMs = { 5_000_000L })
        monitor.setConfigured(true)
        monitor.onStateSnapshotJson(
            JSONObject(
                """
                {
                  "service_status": "ok",
                  "compatibility": {
                    "overall_status": "degraded",
                    "schema_warnings": ["legacy schema"]
                  },
                  "active_count": 5,
                  "attention_required_count": 2
                }
                """.trimIndent()
            )
        )
        assertEquals(5, monitor.currentSnapshot().activeConversations)
        assertEquals(2, monitor.currentSnapshot().attentionRequiredCount)
        assertEquals("degraded", monitor.currentSnapshot().compatibility.overallStatus)

        monitor.onStateSnapshotJson(JSONObject("""{"event_type": "heartbeat_tick"}"""))
        assertEquals(ConnectionState.CONNECTED, monitor.currentSnapshot().connectionState)
        assertEquals("ok", monitor.currentSnapshot().monitoringServiceStatus)
        assertEquals(5, monitor.currentSnapshot().activeConversations)
        assertEquals(2, monitor.currentSnapshot().attentionRequiredCount)
        assertEquals("degraded", monitor.currentSnapshot().compatibility.overallStatus)
        assertEquals(listOf("legacy schema"), monitor.currentSnapshot().compatibility.warnings)
    }
}
