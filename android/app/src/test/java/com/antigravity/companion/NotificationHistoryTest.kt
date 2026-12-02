package com.antigravity.companion

import com.antigravity.companion.data.InMemoryNotificationHistoryStore
import com.antigravity.companion.data.NotificationRepository
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.model.ServerConfig
import com.antigravity.companion.model.WsEventFrame
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NotificationHistoryTest {

    @Test
    fun `deduplicates across live websocket push and http catchup`() {
        val repo = NotificationRepository(InMemoryNotificationHistoryStore())

        val wsJson = """
            {
              "type": "notification",
              "data": {
                "notification_id": "notif-101",
                "dedup_key": "task_completed:cid1:3:stop",
                "category": "task_completed",
                "priority": "high",
                "workspace_name": "remote_anti",
                "conversation_title": "Implement Stage 1",
                "short_description": "All 5 checklist items completed",
                "timestamp": "2026-12-02T10:15:00Z",
                "execution_duration_sec": 42.5,
                "conversation_id": "cid-1"
              }
            }
        """.trimIndent()

        val frame = WsEventFrame.parse(wsJson)
        assertNotNull(frame)
        val liveRecord = NotificationRecord.fromJson(frame!!.data)

        assertTrue(repo.ingestLivePush(liveRecord))
        // Duplicate push should be ignored
        assertFalse(repo.ingestLivePush(liveRecord))

        // Catch-up batch contains notif-101 plus a newer notif-102
        val catchUp = listOf(
            liveRecord,
            NotificationRecord.fromJson(
                JSONObject(
                    """
                    {
                      "notification_id": "notif-102",
                      "dedup_key": "user_input_required:cid2:1:ask",
                      "category": "user_input_required",
                      "priority": "high",
                      "workspace_name": "remote_anti",
                      "conversation_title": "Need clarification",
                      "short_description": "Agent asked a question",
                      "timestamp": "2026-12-02T10:16:00Z",
                      "conversation_id": "cid-2"
                    }
                    """.trimIndent()
                )
            )
        )

        val newlyAdded = repo.ingestCatchUp(catchUp)
        assertEquals(1, newlyAdded.size)
        assertEquals("notif-102", newlyAdded[0].notificationId)

        val history = repo.getHistory()
        assertEquals(2, history.size)
        // Newest first
        assertEquals("notif-102", history[0].notificationId)
        assertEquals(NotificationCategory.USER_INPUT_REQUIRED, history[0].category)
        assertEquals("notif-101", history[1].notificationId)
        assertEquals(42.5, history[1].executionDurationSec ?: 0.0, 0.001)
    }

    @Test
    fun `pairing json parsing normalizes cert sha256`() {
        val raw = """
            {
              "server_url": "https://100.90.10.2:8443",
              "auth_token": "tok-abc",
              "hmac_secret": "sec-xyz",
              "cert_sha256": "AA:BB:CC:DD",
              "device_name": "pixel-8"
            }
        """.trimIndent()
        val cfg = ServerConfig.fromPairingJson(raw)
        assertEquals("https://100.90.10.2:8443", cfg.serverUrl)
        assertEquals("tok-abc", cfg.authToken)
        assertEquals("sec-xyz", cfg.hmacSecret)
        assertEquals("aabbccdd", cfg.certSha256)
        assertEquals("pixel-8", cfg.deviceName)
        assertTrue(cfg.isConfigured)
    }
}
