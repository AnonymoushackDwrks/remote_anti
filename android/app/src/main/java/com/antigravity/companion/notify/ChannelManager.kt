package com.antigravity.companion.notify

import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.media.AudioAttributes
import android.media.RingtoneManager
import android.net.Uri
import android.provider.Settings
import com.antigravity.companion.R
import com.antigravity.companion.model.AppPreferences
import com.antigravity.companion.model.CategoryPreference
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.NotificationPriority

class ChannelManager(private val context: Context) {

    private val notificationManager: NotificationManager =
        context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

    fun ensureForegroundServiceChannel(): String {
        val existing = notificationManager.getNotificationChannel(SERVICE_CHANNEL_ID)
        if (existing == null) {
            val channel = NotificationChannel(
                SERVICE_CHANNEL_ID,
                context.getString(R.string.fg_channel_name),
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = context.getString(R.string.fg_channel_desc)
                setShowBadge(false)
                enableVibration(false)
                enableLights(false)
                setSound(null, null)
            }
            notificationManager.createNotificationChannel(channel)
        }
        return SERVICE_CHANNEL_ID
    }

    fun ensureAllCategoryChannels(prefs: AppPreferences) {
        ensureForegroundServiceChannel()
        for (cat in NotificationCategory.entries) {
            val catPref = prefs.categoryPref(cat)
            val id = QuietHours.channelIdFor(cat, catPref.channelVersion)
            if (notificationManager.getNotificationChannel(id) == null) {
                createChannel(cat, catPref)
            }
        }
    }

    fun updateCategoryChannel(
        prefs: AppPreferences,
        category: NotificationCategory,
        candidate: CategoryPreference
    ): AppPreferences {
        val current = prefs.categoryPref(category)
        val updatedPref = if (QuietHours.requiresChannelBump(current, candidate)) {
            val oldChannelId = QuietHours.channelIdFor(category, current.channelVersion)
            notificationManager.deleteNotificationChannel(oldChannelId)
            val nextVersion = current.channelVersion + 1
            val bumped = candidate.copy(channelVersion = nextVersion)
            createChannel(category, bumped)
            bumped
        } else {
            val id = QuietHours.channelIdFor(category, current.channelVersion)
            if (notificationManager.getNotificationChannel(id) == null) {
                createChannel(category, candidate.copy(channelVersion = current.channelVersion))
            }
            candidate.copy(channelVersion = current.channelVersion)
        }
        return prefs.withCategoryPref(category, updatedPref)
    }

    fun channelIdFor(prefs: AppPreferences, category: NotificationCategory): String {
        val catPref = prefs.categoryPref(category)
        val id = QuietHours.channelIdFor(category, catPref.channelVersion)
        if (notificationManager.getNotificationChannel(id) == null) {
            createChannel(category, catPref)
        }
        return id
    }

    fun buildChannelSettingsIntent(channelId: String): Intent {
        return Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS).apply {
            putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
            putExtra(Settings.EXTRA_CHANNEL_ID, channelId)
        }
    }

    private fun createChannel(category: NotificationCategory, pref: CategoryPreference) {
        val channelId = QuietHours.channelIdFor(category, pref.channelVersion)
        val importance = when {
            pref.silent -> NotificationManager.IMPORTANCE_LOW
            pref.priority == NotificationPriority.HIGH -> NotificationManager.IMPORTANCE_HIGH
            pref.priority == NotificationPriority.LOW -> NotificationManager.IMPORTANCE_LOW
            else -> NotificationManager.IMPORTANCE_DEFAULT
        }
        val channel = NotificationChannel(channelId, category.displayName, importance).apply {
            description = category.description
            enableVibration(!pref.silent && pref.vibrationEnabled)
            if (!pref.silent && pref.vibrationEnabled) {
                vibrationPattern = longArrayOf(0L, 200L, 100L, 200L)
            }
            enableLights(!pref.silent && pref.flashLedEnabled)
            if (!pref.silent && pref.flashLedEnabled) {
                lightColor = Color.BLUE
            }
            if (pref.silent) {
                setSound(null, null)
            } else {
                val uri = pref.soundUri?.let { Uri.parse(it) }
                    ?: RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
                val attrs = AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                    .build()
                setSound(uri, attrs)
            }
        }
        notificationManager.createNotificationChannel(channel)
    }

    companion object {
        const val SERVICE_CHANNEL_ID = "service_status_v1"
    }
}
