package com.antigravity.companion.service

import android.content.Context
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.antigravity.companion.CompanionApp
import com.antigravity.companion.net.ApiResult
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

class HeartbeatWorker(
    appContext: Context,
    params: WorkerParameters
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val app = applicationContext as CompanionApp
        val cfg = app.preferencesStore.loadServerConfig()
        if (!cfg.isConfigured) {
            app.connectionMonitor.setConfigured(false)
            app.publishConnectionSnapshot()
            return@withContext Result.success()
        }

        val online = app.isPhoneNetworkOnline()
        when (val hbRes = app.apiClient.getHeartbeat(cfg)) {
            is ApiResult.Success -> {
                app.connectionMonitor.onHeartbeat(hbRes.data)
                app.publishConnectionSnapshot()
                app.syncOnceWithServer()
                Result.success()
            }
            is ApiResult.Failure -> {
                val alert = app.connectionMonitor.onNetworkFailure(
                    phoneNetworkOnline = online,
                    isConnectionRefusedOr502 = hbRes.isConnectionRefused,
                    reason = hbRes.message
                )
                app.handleLocalCategoryG(alert)
                app.publishConnectionSnapshot()
                Result.retry()
            }
        }
    }

    companion object {
        private const val PERIODIC_WORK_NAME = "ag_companion_heartbeat_periodic"
        private const val CATCHUP_WORK_NAME = "ag_companion_catchup_now"

        fun schedulePeriodic(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()

            val req = PeriodicWorkRequestBuilder<HeartbeatWorker>(15, TimeUnit.MINUTES)
                .setConstraints(constraints)
                .build()

            WorkManager.getInstance(context.applicationContext).enqueueUniquePeriodicWork(
                PERIODIC_WORK_NAME,
                ExistingPeriodicWorkPolicy.KEEP,
                req
            )
        }

        fun triggerImmediateCatchUp(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()

            val req = OneTimeWorkRequestBuilder<HeartbeatWorker>()
                .setConstraints(constraints)
                .build()

            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                CATCHUP_WORK_NAME,
                ExistingWorkPolicy.REPLACE,
                req
            )
        }
    }
}
