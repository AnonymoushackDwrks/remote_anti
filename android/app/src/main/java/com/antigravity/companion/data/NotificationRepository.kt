package com.antigravity.companion.data

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import com.antigravity.companion.model.NotificationRecord
import org.json.JSONObject

interface NotificationHistoryStore {
    fun contains(notificationId: String): Boolean
    fun insertIfNew(record: NotificationRecord): Boolean
    fun listAll(limit: Int = 500): List<NotificationRecord>
    fun markAcknowledged(notificationId: String)
    fun latestTimestamp(): String?
    fun clear()
}

class InMemoryNotificationHistoryStore(
    private val maxItems: Int = 1000
) : NotificationHistoryStore {

    private val records = LinkedHashMap<String, NotificationRecord>()

    @Synchronized
    override fun contains(notificationId: String): Boolean = records.containsKey(notificationId)

    @Synchronized
    override fun insertIfNew(record: NotificationRecord): Boolean {
        if (record.notificationId.isBlank() || records.containsKey(record.notificationId)) {
            return false
        }
        records[record.notificationId] = record
        trimToMax()
        return true
    }

    @Synchronized
    override fun listAll(limit: Int): List<NotificationRecord> {
        return records.values
            .sortedByDescending { it.timestamp }
            .take(limit.coerceAtLeast(1))
    }

    @Synchronized
    override fun markAcknowledged(notificationId: String) {
        val existing = records[notificationId] ?: return
        records[notificationId] = existing.copy(acknowledged = true)
    }

    @Synchronized
    override fun latestTimestamp(): String? {
        return records.values.maxByOrNull { it.timestamp }?.timestamp
    }

    @Synchronized
    override fun clear() {
        records.clear()
    }

    private fun trimToMax() {
        if (records.size <= maxItems) return
        val ordered = records.values.sortedByDescending { it.timestamp }.take(maxItems)
        records.clear()
        for (item in ordered) {
            records[item.notificationId] = item
        }
    }
}

class SqliteNotificationHistoryStore(
    context: Context,
    private val maxItems: Int = 1000
) : SQLiteOpenHelper(context.applicationContext, DB_NAME, null, DB_VERSION),
    NotificationHistoryStore {

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS notification_history (
                notification_id TEXT PRIMARY KEY,
                occurred_at TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL
            )
            """.trimIndent()
        )
        db.execSQL(
            "CREATE INDEX IF NOT EXISTS idx_history_occurred ON notification_history(occurred_at DESC)"
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        // Initial schema version 1
    }

    @Synchronized
    override fun contains(notificationId: String): Boolean {
        readableDatabase.rawQuery(
            "SELECT 1 FROM notification_history WHERE notification_id = ? LIMIT 1",
            arrayOf(notificationId)
        ).use { cursor ->
            return cursor.moveToFirst()
        }
    }

    @Synchronized
    override fun insertIfNew(record: NotificationRecord): Boolean {
        if (record.notificationId.isBlank()) return false
        val values = ContentValues().apply {
            put("notification_id", record.notificationId)
            put("occurred_at", record.timestamp)
            put("acknowledged", if (record.acknowledged) 1 else 0)
            put("payload_json", record.toJson().toString())
        }
        val rowId = writableDatabase.insertWithOnConflict(
            "notification_history",
            null,
            values,
            SQLiteDatabase.CONFLICT_IGNORE
        )
        if (rowId == -1L) return false
        writableDatabase.execSQL(
            """
            DELETE FROM notification_history
            WHERE notification_id NOT IN (
                SELECT notification_id FROM notification_history
                ORDER BY occurred_at DESC
                LIMIT ?
            )
            """.trimIndent(),
            arrayOf(maxItems.toString())
        )
        return true
    }

    @Synchronized
    override fun listAll(limit: Int): List<NotificationRecord> {
        val out = mutableListOf<NotificationRecord>()
        readableDatabase.rawQuery(
            "SELECT payload_json, acknowledged FROM notification_history ORDER BY occurred_at DESC LIMIT ?",
            arrayOf(limit.coerceAtLeast(1).toString())
        ).use { cursor ->
            while (cursor.moveToNext()) {
                val raw = cursor.getString(0)
                val acked = cursor.getInt(1) != 0
                try {
                    val rec = NotificationRecord.fromJson(JSONObject(raw))
                    out.add(if (acked && !rec.acknowledged) rec.copy(acknowledged = true) else rec)
                } catch (_: Exception) {
                    // Skip malformed legacy row safely
                }
            }
        }
        return out
    }

    @Synchronized
    override fun markAcknowledged(notificationId: String) {
        val values = ContentValues().apply { put("acknowledged", 1) }
        writableDatabase.update(
            "notification_history",
            values,
            "notification_id = ?",
            arrayOf(notificationId)
        )
    }

    @Synchronized
    override fun latestTimestamp(): String? {
        readableDatabase.rawQuery(
            "SELECT occurred_at FROM notification_history ORDER BY occurred_at DESC LIMIT 1",
            emptyArray()
        ).use { cursor ->
            return if (cursor.moveToFirst()) cursor.getString(0) else null
        }
    }

    @Synchronized
    override fun clear() {
        writableDatabase.delete("notification_history", null, null)
    }

    companion object {
        private const val DB_NAME = "antigravity_companion.db"
        private const val DB_VERSION = 1
    }
}

class NotificationRepository(
    private val store: NotificationHistoryStore
) {
    /**
     * Ingests a single live push notification (e.g. from WebSocket).
     * Returns true if newly stored (should notify user), false if duplicate.
     */
    fun ingestLivePush(record: NotificationRecord): Boolean {
        return store.insertIfNew(record)
    }

    /**
     * Ingests a catch-up batch from GET /api/v1/notifications?since=...
     * Returns only the newly discovered records in chronological order.
     */
    fun ingestCatchUp(records: List<NotificationRecord>): List<NotificationRecord> {
        val newlyAdded = mutableListOf<NotificationRecord>()
        for (record in records.sortedBy { it.timestamp }) {
            if (store.insertIfNew(record)) {
                newlyAdded.add(record)
            }
        }
        return newlyAdded
    }

    fun getHistory(limit: Int = 500): List<NotificationRecord> = store.listAll(limit)

    fun getLatestPreview(limit: Int = 10): List<NotificationRecord> = store.listAll(limit)

    fun markAcknowledged(notificationId: String) = store.markAcknowledged(notificationId)

    fun latestTimestamp(): String? = store.latestTimestamp()
}
