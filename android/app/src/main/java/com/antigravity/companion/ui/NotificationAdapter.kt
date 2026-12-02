package com.antigravity.companion.ui

import android.view.LayoutInflater
import android.view.ViewGroup
import androidx.recyclerview.widget.DiffUtil
import androidx.recyclerview.widget.ListAdapter
import androidx.recyclerview.widget.RecyclerView
import com.antigravity.companion.databinding.ItemNotificationBinding
import com.antigravity.companion.model.NotificationRecord

class NotificationAdapter :
    ListAdapter<NotificationRecord, NotificationAdapter.ViewHolder>(DIFF_CALLBACK) {

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): ViewHolder {
        val binding = ItemNotificationBinding.inflate(
            LayoutInflater.from(parent.context),
            parent,
            false
        )
        return ViewHolder(binding)
    }

    override fun onBindViewHolder(holder: ViewHolder, position: Int) {
        holder.bind(getItem(position))
    }

    class ViewHolder(
        private val binding: ItemNotificationBinding
    ) : RecyclerView.ViewHolder(binding.root) {

        fun bind(item: NotificationRecord) {
            binding.tvItemCategory.text = "${item.category.code} • ${item.category.wireKey}"
            binding.tvItemWorkspace.text = item.workspaceName
            binding.tvItemTimestamp.text = formatTimestamp(item.timestamp)
            binding.tvItemTitle.text = item.conversationTitle
            binding.tvItemDescription.text = item.shortDescription.ifBlank { item.category.displayName }

            val metaParts = mutableListOf<String>()
            item.executionDurationSec?.let {
                metaParts.add("Duration: ${String.format("%.1fs", it)}")
            }
            if (item.conversationId.isNotBlank()) {
                metaParts.add("ID: ${item.conversationId.take(12)}")
            }
            if (!item.metadata.attentionLevel.isNullOrBlank()) {
                metaParts.add(item.metadata.attentionLevel)
            }
            binding.tvItemMeta.text = metaParts.joinToString("  •  ")
        }

        private fun formatTimestamp(ts: String): String {
            if (ts.length >= 19 && ts.contains("T")) {
                return ts.substring(11, 19) + " UTC"
            }
            return ts
        }
    }

    companion object {
        private val DIFF_CALLBACK = object : DiffUtil.ItemCallback<NotificationRecord>() {
            override fun areItemsTheSame(
                oldItem: NotificationRecord,
                newItem: NotificationRecord
            ): Boolean = oldItem.notificationId == newItem.notificationId

            override fun areContentsTheSame(
                oldItem: NotificationRecord,
                newItem: NotificationRecord
            ): Boolean = oldItem == newItem
        }
    }
}
