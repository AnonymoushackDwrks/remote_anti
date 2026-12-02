package com.antigravity.companion.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.antigravity.companion.data.PreferencesStore

class BootCompletedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED) return
        val cfg = PreferencesStore(context).loadServerConfig()
        if (cfg.isConfigured) {
            HeartbeatWorker.schedulePeriodic(context)
            try {
                CompanionForegroundService.startOrReconfigure(context)
            } catch (_: Exception) {
                // On Android 14+/15+ background start restrictions, WorkManager handles catch-up cleanly
                HeartbeatWorker.triggerImmediateCatchUp(context)
            }
        }
    }
}
