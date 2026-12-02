package com.antigravity.companion

import com.antigravity.companion.model.AppPreferences
import com.antigravity.companion.model.CategoryPreference
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.NotificationMetadata
import com.antigravity.companion.model.NotificationPriority
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.model.QuietHoursConfig
import com.antigravity.companion.notify.QuietHours
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class QuietHoursAndChannelTest {

    @Test
    fun `quiet hours handles overnight wrap around`() {
        val cfg = QuietHoursConfig(enabled = true, startHhmm = "22:00", endHhmm = "07:00")
        assertTrue(QuietHours.isWithinQuietHours(22 * 60, cfg))
        assertTrue(QuietHours.isWithinQuietHours(23 * 60 + 45, cfg))
        assertTrue(QuietHours.isWithinQuietHours(0, cfg))
        assertTrue(QuietHours.isWithinQuietHours(6 * 60 + 59, cfg))
        assertFalse(QuietHours.isWithinQuietHours(7 * 60, cfg))
        assertFalse(QuietHours.isWithinQuietHours(15 * 60, cfg))
    }

    @Test
    fun `quiet hours handles same day window and invalid input safely`() {
        val sameDay = QuietHoursConfig(enabled = true, startHhmm = "13:00", endHhmm = "14:30")
        assertTrue(QuietHours.isWithinQuietHours(13 * 60 + 15, sameDay))
        assertFalse(QuietHours.isWithinQuietHours(14 * 60 + 30, sameDay))

        val invalid = QuietHoursConfig(enabled = true, startHhmm = "99:99", endHhmm = "07:00")
        assertFalse(QuietHours.isWithinQuietHours(12 * 60, invalid))
    }

    @Test
    fun `channel id versioning and bump detection`() {
        assertEquals(
            "cat_task_completed_v1",
            QuietHours.channelIdFor(NotificationCategory.TASK_COMPLETED, 1)
        )
        assertEquals(
            "cat_task_completed_v3",
            QuietHours.channelIdFor(NotificationCategory.TASK_COMPLETED, 3)
        )

        val base = CategoryPreference.defaultFor(NotificationCategory.TASK_COMPLETED)
        assertFalse(QuietHours.requiresChannelBump(base, base.copy(enabled = false)))
        assertTrue(QuietHours.requiresChannelBump(base, base.copy(soundUri = "content://ringtone/42")))
        assertTrue(QuietHours.requiresChannelBump(base, base.copy(vibrationEnabled = !base.vibrationEnabled)))
        assertTrue(QuietHours.requiresChannelBump(base, base.copy(flashLedEnabled = true)))
        assertTrue(QuietHours.requiresChannelBump(base, base.copy(priority = NotificationPriority.LOW)))
    }

    @Test
    fun `recoverable errors and subagent filters behave per preferences`() {
        val recoverable = NotificationRecord(
            notificationId = "n-rec",
            dedupKey = "k-rec",
            category = NotificationCategory.ERROR,
            priority = NotificationPriority.DEFAULT,
            workspaceName = "repo",
            conversationTitle = "Fix build",
            shortDescription = "Tool failed transiently",
            timestamp = "2026-12-02T12:00:00Z",
            metadata = NotificationMetadata(errorKind = "recoverable")
        )
        val terminal = recoverable.copy(
            notificationId = "n-term",
            metadata = NotificationMetadata(errorKind = "terminal")
        )
        val subagent = NotificationRecord(
            notificationId = "n-sub",
            dedupKey = "k-sub",
            category = NotificationCategory.RESPONSE_COMPLETED,
            priority = NotificationPriority.DEFAULT,
            workspaceName = "repo",
            conversationTitle = "Subtask",
            shortDescription = "Subagent finished",
            timestamp = "2026-12-02T12:01:00Z",
            metadata = NotificationMetadata(parentConversationId = "parent-cid-1")
        )

        val defaults = AppPreferences()
        assertFalse(QuietHours.shouldDispatchNotification(defaults, recoverable))
        assertTrue(QuietHours.shouldDispatchNotification(defaults, terminal))
        assertTrue(QuietHours.shouldDispatchNotification(defaults, subagent))

        val custom = defaults.copy(notifyRecoverableErrors = true, notifySubagents = false)
        assertTrue(QuietHours.shouldDispatchNotification(custom, recoverable))
        assertFalse(QuietHours.shouldDispatchNotification(custom, subagent))
    }
}
