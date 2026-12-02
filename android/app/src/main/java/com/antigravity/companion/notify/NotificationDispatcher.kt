package com.antigravity.companion.notify

import android.Manifest
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.antigravity.companion.R
import com.antigravity.companion.model.AppPreferences
import com.antigravity.companion.model.NotificationPriority
import com.antigravity.companion.model.NotificationRecord
import com.antigravity.companion.ui.MainActivity

class NotificationDispatcher(
    private val context: Context,
    private val channelManager: ChannelManager
) {
    fun hasPostNotificationPermission(): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) return false
        }
        return NotificationManagerCompat.from(context).areNotificationsEnabled()
    }

    fun dispatch(prefs: AppPreferences, record: NotificationRecord): Boolean {
        if (!QuietHours.shouldDispatchNotification(prefs, record)) {
            return false
        }
        if (!hasPostNotificationPermission()) {
            return false
        }

        val channelId = channelManager.channelIdFor(prefs, record.category)
        val catPref = prefs.categoryPref(record.category)
        val suppressSound = QuietHours.shouldSuppressAlertSound(prefs, record.category)

        val openAppIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pendingIntent = PendingIntent.getActivity(
            context,
            record.notificationId.hashCode(),
            openAppIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val durationSuffix = record.executionDurationSec?.let {
            " (${String.format("%.1fs", it)})"
        } ?: ""
        val title = "[${record.category.code}] ${record.workspaceName}: ${record.conversationTitle}"
        val body = buildString {
            append(record.shortDescription.ifBlank { record.category.displayName })
            if (durationSuffix.isNotEmpty()) append(durationSuffix)
            if (record.conversationId.isNotBlank()) {
                append(" • ${record.conversationId.take(8)}")
            }
        }

        val compatPriority = when {
            suppressSound -> NotificationCompat.PRIORITY_LOW
            catPref.priority == NotificationPriority.HIGH -> NotificationCompat.PRIORITY_HIGH
            catPref.priority == NotificationPriority.LOW -> NotificationCompat.PRIORITY_LOW
            else -> NotificationCompat.PRIORITY_DEFAULT
        }

        val builder = NotificationCompat.Builder(context, channelId)
            .setSmallIcon(R.drawable.ic_notification_status)
            .setContentTitle(title)
            .setContentText(record.shortDescription.ifBlank { record.category.displayName })
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(compatPriority)
            .setContentIntent(pendingIntent)
            .setAutoCancel(true)
            .setSilent(suppressSound)

        return try {
            NotificationManagerCompat.from(context)
                .notify(record.notificationId.hashCode(), builder.build())
            true
        } catch (_: SecurityException) {
            false
        }
    }
}
