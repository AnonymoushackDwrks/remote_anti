package com.antigravity.companion.notify

import com.antigravity.companion.model.AppPreferences
import com.antigravity.companion.model.CategoryPreference
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.model.QuietHoursConfig
import java.time.LocalTime

object QuietHours {

    fun channelIdFor(category: NotificationCategory, version: Int): String {
        return "cat_${category.wireKey}_v${version.coerceAtLeast(1)}"
    }

    fun parseHhmmMinutes(hhmm: String): Int? {
        val parts = hhmm.trim().split(":")
        if (parts.size != 2) return null
        val h = parts[0].toIntOrNull() ?: return null
        val m = parts[1].toIntOrNull() ?: return null
        if (h !in 0..23 || m !in 0..59) return null
        return h * 60 + m
    }

    fun isValidHhmm(hhmm: String): Boolean = parseHhmmMinutes(hhmm) != null

    fun isWithinQuietHours(minutesOfDay: Int, config: QuietHoursConfig): Boolean {
        if (!config.enabled) return false
        val start = parseHhmmMinutes(config.startHhmm) ?: return false
        val end = parseHhmmMinutes(config.endHhmm) ?: return false
        if (start == end) return false
        val current = minutesOfDay.mod(24 * 60)
        return if (start < end) {
            current in start until end
        } else {
            current >= start || current < end
        }
    }

    fun currentMinutesOfDay(): Int {
        val now = LocalTime.now()
        return now.hour * 60 + now.minute
    }

    fun shouldSuppressAlertSound(
        prefs: AppPreferences,
        category: NotificationCategory,
        minutesOfDay: Int = currentMinutesOfDay()
    ): Boolean {
        val catPref = prefs.categoryPref(category)
        return catPref.silent || isWithinQuietHours(minutesOfDay, prefs.quietHours)
    }

    fun shouldDispatchNotification(
        prefs: AppPreferences,
        record: NotificationRecord
    ): Boolean {
        val catPref = prefs.categoryPref(record.category)
        if (!catPref.enabled) return false

        if (record.category == NotificationCategory.ERROR &&
            record.metadata.errorKind.equals("recoverable", ignoreCase = true) &&
            !prefs.notifyRecoverableErrors
        ) {
            return false
        }

        if (!record.metadata.parentConversationId.isNullOrBlank() && !prefs.notifySubagents) {
            return false
        }

        return true
    }

    fun requiresChannelBump(oldPref: CategoryPreference, newPref: CategoryPreference): Boolean {
        return oldPref.soundUri != newPref.soundUri ||
            oldPref.vibrationEnabled != newPref.vibrationEnabled ||
            oldPref.flashLedEnabled != newPref.flashLedEnabled ||
            oldPref.silent != newPref.silent ||
            oldPref.priority != newPref.priority
    }
}
