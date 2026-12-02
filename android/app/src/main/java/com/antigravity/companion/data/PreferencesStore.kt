package com.antigravity.companion.data

import android.content.Context
import android.content.SharedPreferences
import com.antigravity.companion.model.AppPreferences
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.ServerConfig
import org.json.JSONObject

class PreferencesStore(context: Context) {

    private val prefs: SharedPreferences = context.applicationContext.getSharedPreferences(
        PREFS_NAME,
        Context.MODE_PRIVATE
    )

    fun loadServerConfig(): ServerConfig {
        return ServerConfig(
            serverUrl = prefs.getString(KEY_SERVER_URL, "") ?: "",
            authToken = prefs.getString(KEY_AUTH_TOKEN, "") ?: "",
            hmacSecret = prefs.getString(KEY_HMAC_SECRET, "") ?: "",
            certSha256 = prefs.getString(KEY_CERT_SHA256, "") ?: "",
            deviceName = prefs.getString(KEY_DEVICE_NAME, "android-companion") ?: "android-companion"
        )
    }

    fun saveServerConfig(config: ServerConfig) {
        prefs.edit()
            .putString(KEY_SERVER_URL, config.serverUrl.trim())
            .putString(KEY_AUTH_TOKEN, config.authToken.trim())
            .putString(KEY_HMAC_SECRET, config.hmacSecret.trim())
            .putString(KEY_CERT_SHA256, config.certSha256.replace(":", "").trim().lowercase())
            .putString(KEY_DEVICE_NAME, config.deviceName.ifBlank { "android-companion" })
            .apply()
    }

    fun loadAppPreferences(): AppPreferences {
        val raw = prefs.getString(KEY_APP_PREFS_JSON, null) ?: return AppPreferences()
        return try {
            AppPreferences.fromJson(JSONObject(raw))
        } catch (_: Exception) {
            AppPreferences()
        }
    }

    fun saveAppPreferences(appPreferences: AppPreferences) {
        prefs.edit()
            .putString(KEY_APP_PREFS_JSON, appPreferences.toLocalJson().toString())
            .apply()
    }

    fun mergeRemotePreferences(remote: AppPreferences): AppPreferences {
        val local = loadAppPreferences()
        val mergedCategories = NotificationCategory.entries.associateWith { cat ->
            val localCat = local.categoryPref(cat)
            val remoteCat = remote.categoryPref(cat)
            localCat.copy(enabled = remoteCat.enabled)
        }
        val merged = local.copy(
            categories = mergedCategories,
            notifyRecoverableErrors = remote.notifyRecoverableErrors,
            notifySubagents = remote.notifySubagents,
            quietHours = remote.quietHours
        )
        saveAppPreferences(merged)
        return merged
    }

    fun getLastNotificationCursor(): String? {
        return prefs.getString(KEY_LAST_NOTIF_CURSOR, null)?.takeIf { it.isNotBlank() }
    }

    fun setLastNotificationCursor(cursor: String?) {
        prefs.edit().putString(KEY_LAST_NOTIF_CURSOR, cursor ?: "").apply()
    }

    companion object {
        private const val PREFS_NAME = "antigravity_companion_prefs"
        private const val KEY_SERVER_URL = "server_url"
        private const val KEY_AUTH_TOKEN = "auth_token"
        private const val KEY_HMAC_SECRET = "hmac_secret"
        private const val KEY_CERT_SHA256 = "cert_sha256"
        private const val KEY_DEVICE_NAME = "device_name"
        private const val KEY_APP_PREFS_JSON = "app_preferences_json"
        private const val KEY_LAST_NOTIF_CURSOR = "last_notification_cursor"
    }
}
