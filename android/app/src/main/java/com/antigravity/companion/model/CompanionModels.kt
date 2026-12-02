package com.antigravity.companion.model

import org.json.JSONArray
import org.json.JSONObject

enum class ConnectionState(val wireValue: String, val displayLabel: String) {
    CONNECTED("connected", "Connected"),
    TEMPORARILY_UNREACHABLE("temporarily_unreachable", "Temporarily Unreachable"),
    MONITORING_SERVICE_OFFLINE("monitoring_service_offline", "Monitoring Service Offline"),
    UNKNOWN("unknown", "Connection Unknown");

    companion object {
        fun fromWire(value: String?): ConnectionState {
            return entries.firstOrNull { it.wireValue == value } ?: UNKNOWN
        }
    }
}

enum class NotificationCategory(
    val wireKey: String,
    val code: String,
    val displayName: String,
    val description: String,
    val defaultPriority: NotificationPriority
) {
    RESPONSE_COMPLETED(
        wireKey = "response_completed",
        code = "A",
        displayName = "A. Response Completed",
        description = "Agent finished generating a response (notes if background work continues)",
        defaultPriority = NotificationPriority.DEFAULT
    ),
    TASK_COMPLETED(
        wireKey = "task_completed",
        code = "B",
        displayName = "B. Task Completed",
        description = "Monitored execution or verified checklist completed",
        defaultPriority = NotificationPriority.HIGH
    ),
    USER_INPUT_REQUIRED(
        wireKey = "user_input_required",
        code = "C",
        displayName = "C. User Input Required",
        description = "Agent asked a question and is waiting for your reply",
        defaultPriority = NotificationPriority.HIGH
    ),
    APPROVAL_REQUIRED(
        wireKey = "approval_required",
        code = "D",
        displayName = "D. Approval / Attention Required",
        description = "Command approval, artifact review, or possible attention needed",
        defaultPriority = NotificationPriority.HIGH
    ),
    ERROR(
        wireKey = "error",
        code = "E",
        displayName = "E. Error",
        description = "Terminal failure (or recoverable tool error if enabled)",
        defaultPriority = NotificationPriority.HIGH
    ),
    CANCELLATION(
        wireKey = "cancellation",
        code = "F",
        displayName = "F. Cancellation",
        description = "Monitored conversation execution was cancelled",
        defaultPriority = NotificationPriority.DEFAULT
    ),
    CONNECTION_LOST(
        wireKey = "connection_lost",
        code = "G",
        displayName = "G. Connection Lost",
        description = "Local alert when laptop or monitoring service disconnects",
        defaultPriority = NotificationPriority.DEFAULT
    );

    companion object {
        fun fromWire(value: String?): NotificationCategory? {
            return entries.firstOrNull {
                it.wireKey.equals(value, ignoreCase = true) ||
                    it.code.equals(value, ignoreCase = true)
            }
        }
    }
}

enum class NotificationPriority(val wireValue: String, val label: String) {
    HIGH("high", "High"),
    DEFAULT("default", "Default"),
    LOW("low", "Low");

    companion object {
        fun fromWire(value: String?): NotificationPriority {
            return entries.firstOrNull { it.wireValue.equals(value, ignoreCase = true) } ?: DEFAULT
        }
    }
}

data class CategoryPreference(
    val enabled: Boolean = true,
    val soundUri: String? = null,
    val vibrationEnabled: Boolean = true,
    val flashLedEnabled: Boolean = false,
    val silent: Boolean = false,
    val priority: NotificationPriority = NotificationPriority.DEFAULT,
    val channelVersion: Int = 1
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("enabled", enabled)
        put("sound_uri", soundUri ?: JSONObject.NULL)
        put("vibration_enabled", vibrationEnabled)
        put("flash_led_enabled", flashLedEnabled)
        put("silent", silent)
        put("priority", priority.wireValue)
        put("channel_version", channelVersion)
    }

    companion object {
        fun defaultFor(category: NotificationCategory): CategoryPreference {
            return CategoryPreference(
                enabled = true,
                soundUri = null,
                vibrationEnabled = category.defaultPriority == NotificationPriority.HIGH,
                flashLedEnabled = false,
                silent = false,
                priority = category.defaultPriority,
                channelVersion = 1
            )
        }

        fun fromJson(json: JSONObject?, fallbackCategory: NotificationCategory): CategoryPreference {
            if (json == null) return defaultFor(fallbackCategory)
            val sound = json.optString("sound_uri", "").takeIf { it.isNotBlank() && it != "null" }
            return CategoryPreference(
                enabled = json.optBoolean("enabled", true),
                soundUri = sound,
                vibrationEnabled = json.optBoolean(
                    "vibration_enabled",
                    fallbackCategory.defaultPriority == NotificationPriority.HIGH
                ),
                flashLedEnabled = json.optBoolean("flash_led_enabled", false),
                silent = json.optBoolean("silent", false),
                priority = NotificationPriority.fromWire(
                    json.optString("priority", fallbackCategory.defaultPriority.wireValue)
                ),
                channelVersion = json.optInt("channel_version", 1).coerceAtLeast(1)
            )
        }
    }
}

data class QuietHoursConfig(
    val enabled: Boolean = false,
    val startHhmm: String = "22:00",
    val endHhmm: String = "07:00"
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("enabled", enabled)
        put("start_hhmm", startHhmm)
        put("end_hhmm", endHhmm)
    }

    companion object {
        fun fromJson(json: JSONObject?): QuietHoursConfig {
            if (json == null) return QuietHoursConfig()
            return QuietHoursConfig(
                enabled = json.optBoolean("enabled", false),
                startHhmm = json.optString("start_hhmm", "22:00").ifBlank { "22:00" },
                endHhmm = json.optString("end_hhmm", "07:00").ifBlank { "07:00" }
            )
        }
    }
}

data class AppPreferences(
    val categories: Map<NotificationCategory, CategoryPreference> = defaultCategories(),
    val notifyRecoverableErrors: Boolean = false,
    val notifySubagents: Boolean = true,
    val quietHours: QuietHoursConfig = QuietHoursConfig()
) {
    fun categoryPref(category: NotificationCategory): CategoryPreference {
        return categories[category] ?: CategoryPreference.defaultFor(category)
    }

    fun withCategoryPref(category: NotificationCategory, pref: CategoryPreference): AppPreferences {
        val updated = categories.toMutableMap()
        updated[category] = pref
        return copy(categories = updated)
    }

    fun toLocalJson(): JSONObject = JSONObject().apply {
        val catObj = JSONObject()
        for ((cat, pref) in categories) {
            catObj.put(cat.wireKey, pref.toJson())
        }
        put("categories", catObj)
        put("notify_recoverable_errors", notifyRecoverableErrors)
        put("notify_subagents", notifySubagents)
        put("quiet_hours", quietHours.toJson())
    }

    fun toRemoteSyncJson(): JSONObject = JSONObject().apply {
        val catObj = JSONObject()
        for (cat in NotificationCategory.entries) {
            catObj.put(cat.wireKey, categoryPref(cat).enabled)
        }
        put("categories", catObj)
        put("notify_recoverable_errors", notifyRecoverableErrors)
        put("notify_subagents", notifySubagents)
        put("quiet_hours", quietHours.toJson())
    }

    companion object {
        fun defaultCategories(): Map<NotificationCategory, CategoryPreference> {
            return NotificationCategory.entries.associateWith { CategoryPreference.defaultFor(it) }
        }

        fun fromJson(json: JSONObject?): AppPreferences {
            if (json == null) return AppPreferences()
            val catObj = json.optJSONObject("categories")
            val parsedCats = NotificationCategory.entries.associateWith { cat ->
                if (catObj == null) {
                    CategoryPreference.defaultFor(cat)
                } else {
                    val raw = catObj.opt(cat.wireKey)
                    when (raw) {
                        is JSONObject -> CategoryPreference.fromJson(raw, cat)
                        is Boolean -> CategoryPreference.defaultFor(cat).copy(enabled = raw)
                        else -> CategoryPreference.defaultFor(cat)
                    }
                }
            }
            return AppPreferences(
                categories = parsedCats,
                notifyRecoverableErrors = json.optBoolean("notify_recoverable_errors", false),
                notifySubagents = json.optBoolean("notify_subagents", true),
                quietHours = QuietHoursConfig.fromJson(json.optJSONObject("quiet_hours"))
            )
        }
    }
}

data class ServerConfig(
    val serverUrl: String = "",
    val authToken: String = "",
    val hmacSecret: String = "",
    val certSha256: String = "",
    val deviceName: String = "android-companion"
) {
    val isConfigured: Boolean
        get() = serverUrl.isNotBlank() && authToken.isNotBlank() && hmacSecret.isNotBlank()

    fun normalizedBaseUrl(): String = serverUrl.trim().trimEnd('/')

    companion object {
        fun fromPairingJson(rawJson: String): ServerConfig {
            val obj = JSONObject(rawJson)
            return ServerConfig(
                serverUrl = obj.optString("server_url", obj.optString("url", "")).trim(),
                authToken = obj.optString("auth_token", obj.optString("token", "")).trim(),
                hmacSecret = obj.optString("hmac_secret", "").trim(),
                certSha256 = obj.optString("cert_sha256", "").replace(":", "").trim().lowercase(),
                deviceName = obj.optString("device_name", "android-companion").ifBlank { "android-companion" }
            )
        }
    }
}

data class NotificationMetadata(
    val state: String? = null,
    val confidence: String? = null,
    val backgroundActive: Boolean = false,
    val errorKind: String? = null,
    val attentionLevel: String? = null,
    val parentConversationId: String? = null,
    val checklistDone: Int? = null,
    val checklistTotal: Int? = null
) {
    fun toJson(): JSONObject = JSONObject().apply {
        if (state != null) put("state", state)
        if (confidence != null) put("confidence", confidence)
        put("background_active", backgroundActive)
        if (errorKind != null) put("error_kind", errorKind)
        if (attentionLevel != null) put("attention_level", attentionLevel)
        if (parentConversationId != null) put("parent_conversation_id", parentConversationId)
        if (checklistDone != null && checklistTotal != null) {
            put("checklist_counts", JSONObject().apply {
                put("done", checklistDone)
                put("total", checklistTotal)
            })
        }
    }

    companion object {
        fun fromJson(json: JSONObject?): NotificationMetadata {
            if (json == null) return NotificationMetadata()
            val checklist = json.optJSONObject("checklist_counts")
            return NotificationMetadata(
                state = json.optString("state", "").takeIf { it.isNotBlank() && it != "null" },
                confidence = json.optString("confidence", "").takeIf { it.isNotBlank() && it != "null" },
                backgroundActive = json.optBoolean("background_active", false),
                errorKind = json.optString("error_kind", "").takeIf { it.isNotBlank() && it != "null" },
                attentionLevel = json.optString("attention_level", "")
                    .ifBlank { json.optString("attention_confidence", "") }
                    .takeIf { it.isNotBlank() && it != "null" },
                parentConversationId = json.optString("parent_conversation_id", "")
                    .takeIf { it.isNotBlank() && it != "null" },
                checklistDone = if (checklist != null && checklist.has("done")) checklist.optInt("done") else null,
                checklistTotal = if (checklist != null && checklist.has("total")) checklist.optInt("total") else null
            )
        }
    }
}

data class NotificationRecord(
    val notificationId: String,
    val dedupKey: String,
    val category: NotificationCategory,
    val priority: NotificationPriority,
    val workspaceName: String,
    val conversationTitle: String,
    val shortDescription: String,
    val timestamp: String,
    val executionDurationSec: Double? = null,
    val conversationId: String = "",
    val metadata: NotificationMetadata = NotificationMetadata(),
    val acknowledged: Boolean = false
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("notification_id", notificationId)
        put("dedup_key", dedupKey)
        put("category", category.wireKey)
        put("priority", priority.wireValue)
        put("workspace_name", workspaceName)
        put("conversation_title", conversationTitle)
        put("short_description", shortDescription)
        put("timestamp", timestamp)
        if (executionDurationSec != null) put("execution_duration_sec", executionDurationSec)
        put("conversation_id", conversationId)
        put("metadata", metadata.toJson())
        put("acknowledged", acknowledged)
    }

    companion object {
        fun fromJson(json: JSONObject): NotificationRecord {
            val cat = NotificationCategory.fromWire(json.optString("category"))
                ?: NotificationCategory.RESPONSE_COMPLETED
            val prio = NotificationPriority.fromWire(json.optString("priority", cat.defaultPriority.wireValue))
            val duration = if (json.has("execution_duration_sec") && !json.isNull("execution_duration_sec")) {
                json.optDouble("execution_duration_sec")
            } else if (json.has("duration_sec") && !json.isNull("duration_sec")) {
                json.optDouble("duration_sec")
            } else {
                null
            }
            val desc = json.optString("short_description", json.optString("summary", ""))
            return NotificationRecord(
                notificationId = json.optString("notification_id"),
                dedupKey = json.optString("dedup_key", json.optString("notification_id")),
                category = cat,
                priority = prio,
                workspaceName = json.optString("workspace_name", "unknown"),
                conversationTitle = json.optString("conversation_title", "Untitled conversation"),
                shortDescription = desc.take(160),
                timestamp = json.optString("timestamp", json.optString("occurred_at", "")),
                executionDurationSec = duration?.takeIf { !it.isNaN() },
                conversationId = json.optString("conversation_id", ""),
                metadata = NotificationMetadata.fromJson(json.optJSONObject("metadata")),
                acknowledged = json.optBoolean("acknowledged", false)
            )
        }

        fun listFromJsonArray(array: JSONArray?): List<NotificationRecord> {
            if (array == null) return emptyList()
            val items = ArrayList<NotificationRecord>(array.length())
            for (i in 0 until array.length()) {
                val obj = array.optJSONObject(i) ?: continue
                val id = obj.optString("notification_id")
                if (id.isNotBlank()) {
                    items.add(fromJson(obj))
                }
            }
            return items
        }
    }
}

data class CompatibilitySummary(
    val overallStatus: String = "compatible",
    val warnings: List<String> = emptyList()
) {
    companion object {
        fun fromJson(json: JSONObject?): CompatibilitySummary {
            if (json == null) return CompatibilitySummary()
            val status = json.optString("overall_status", "compatible").ifBlank { "compatible" }
            val warnings = mutableListOf<String>()
            val schemaWarnings = json.optJSONArray("schema_warnings")
            if (schemaWarnings != null) {
                for (i in 0 until schemaWarnings.length()) {
                    warnings.add(schemaWarnings.optString(i))
                }
            }
            val unsupported = json.optJSONArray("unsupported_reasons")
            if (unsupported != null) {
                for (i in 0 until unsupported.length()) {
                    warnings.add(unsupported.optString(i))
                }
            }
            return CompatibilitySummary(overallStatus = status, warnings = warnings.filter { it.isNotBlank() })
        }
    }
}

data class HeartbeatSnapshot(
    val serverTime: String,
    val uptimeSec: Double,
    val activeConversations: Int,
    val attentionRequiredCount: Int,
    val compatibilityStatus: String,
    val sequence: Long,
    val serviceStatus: String = "ok"
) {
    companion object {
        fun fromJson(json: JSONObject): HeartbeatSnapshot {
            return HeartbeatSnapshot(
                serverTime = json.optString("server_time", ""),
                uptimeSec = json.optDouble("uptime_sec", 0.0),
                activeConversations = json.optInt("active_conversations", 0),
                attentionRequiredCount = json.optInt("attention_required_count", 0),
                compatibilityStatus = json.optString("compatibility_status", "compatible"),
                sequence = json.optLong("sequence", 0L),
                serviceStatus = json.optString("service_status", "ok")
            )
        }
    }
}

data class ServiceStatusSnapshot(
    val serviceStatus: String,
    val compatibility: CompatibilitySummary,
    val activeCount: Int,
    val attentionRequiredCount: Int,
    val serverTime: String
) {
    companion object {
        fun fromJson(
            json: JSONObject,
            fallback: ServiceStatusSnapshot? = null
        ): ServiceStatusSnapshot {
            val serviceStatus = if (json.has("service_status") && !json.isNull("service_status")) {
                json.optString("service_status").takeIf { it.isNotBlank() }
                    ?: fallback?.serviceStatus ?: "ok"
            } else {
                fallback?.serviceStatus ?: "ok"
            }

            val compatObj = json.optJSONObject("compatibility")
            val compatibility = when {
                compatObj != null -> CompatibilitySummary.fromJson(compatObj)
                json.has("compatibility_status") && !json.isNull("compatibility_status") -> {
                    val compatStatus = json.optString("compatibility_status").takeIf { it.isNotBlank() }
                    if (compatStatus != null) {
                        val preservedWarnings = if (fallback != null &&
                            fallback.compatibility.overallStatus == compatStatus
                        ) {
                            fallback.compatibility.warnings
                        } else {
                            emptyList()
                        }
                        CompatibilitySummary(overallStatus = compatStatus, warnings = preservedWarnings)
                    } else {
                        fallback?.compatibility ?: CompatibilitySummary()
                    }
                }
                else -> fallback?.compatibility ?: CompatibilitySummary()
            }

            val activeCount = if (json.has("active_count") && !json.isNull("active_count")) {
                json.optInt("active_count", fallback?.activeCount ?: 0)
            } else {
                fallback?.activeCount ?: 0
            }

            val attentionRequiredCount = if (
                json.has("attention_required_count") && !json.isNull("attention_required_count")
            ) {
                json.optInt("attention_required_count", fallback?.attentionRequiredCount ?: 0)
            } else {
                fallback?.attentionRequiredCount ?: 0
            }

            val serverTime = if (json.has("server_time") && !json.isNull("server_time")) {
                json.optString("server_time").ifBlank { fallback?.serverTime ?: "" }
            } else {
                fallback?.serverTime ?: ""
            }

            return ServiceStatusSnapshot(
                serviceStatus = serviceStatus,
                compatibility = compatibility,
                activeCount = activeCount,
                attentionRequiredCount = attentionRequiredCount,
                serverTime = serverTime
            )
        }
    }
}

data class HealthResponse(
    val status: String,
    val version: String
) {
    companion object {
        fun fromJson(json: JSONObject): HealthResponse {
            return HealthResponse(
                status = json.optString("status", "unknown"),
                version = json.optString("version", "unknown")
            )
        }
    }
}

data class WsEventFrame(
    val type: String,
    val data: JSONObject
) {
    companion object {
        fun parse(rawText: String): WsEventFrame? {
            return try {
                val obj = JSONObject(rawText)
                val type = obj.optString("type", "")
                if (type.isBlank()) return null
                val data = obj.optJSONObject("data") ?: JSONObject()
                WsEventFrame(type = type, data = data)
            } catch (_: Exception) {
                null
            }
        }
    }
}
