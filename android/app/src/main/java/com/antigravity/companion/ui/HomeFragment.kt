package com.antigravity.companion.ui

import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import androidx.core.content.ContextCompat
import androidx.fragment.app.Fragment
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import androidx.recyclerview.widget.LinearLayoutManager
import com.antigravity.companion.CompanionApp
import com.antigravity.companion.R
import com.antigravity.companion.data.ConnectionSnapshot
import com.antigravity.companion.databinding.FragmentHomeBinding
import com.antigravity.companion.model.ConnectionState
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class HomeFragment : Fragment() {

    private var _binding: FragmentHomeBinding? = null
    private val binding get() = _binding!!
    private val adapter = NotificationAdapter()

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        _binding = FragmentHomeBinding.inflate(inflater, container, false)
        return binding.root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        val app = requireActivity().application as CompanionApp

        binding.rvLatestNotifications.layoutManager = LinearLayoutManager(requireContext())
        binding.rvLatestNotifications.adapter = adapter

        binding.btnRefresh.setOnClickListener {
            binding.btnRefresh.isEnabled = false
            viewLifecycleOwner.lifecycleScope.launch {
                withContext(Dispatchers.IO) {
                    app.syncOnceWithServer()
                }
                binding.btnRefresh.isEnabled = true
            }
        }

        viewLifecycleOwner.lifecycleScope.launch {
            viewLifecycleOwner.repeatOnLifecycle(Lifecycle.State.STARTED) {
                launch {
                    app.connectionState.collect { snap ->
                        renderConnectionSnapshot(snap)
                    }
                }
                launch {
                    app.notifications.collect { list ->
                        val preview = list.take(10)
                        adapter.submitList(preview)
                        binding.tvEmptyPreview.visibility =
                            if (preview.isEmpty()) View.VISIBLE else View.GONE
                    }
                }
            }
        }
    }

    private fun renderConnectionSnapshot(snap: ConnectionSnapshot) {
        val ctx = requireContext()
        val (labelRes, bgRes, fgRes) = when (snap.connectionState) {
            ConnectionState.CONNECTED -> Triple(
                R.string.status_connected,
                R.color.status_connected_bg,
                R.color.status_connected_fg
            )
            ConnectionState.TEMPORARILY_UNREACHABLE -> Triple(
                R.string.status_temporarily_unreachable,
                R.color.status_unreachable_bg,
                R.color.status_unreachable_fg
            )
            ConnectionState.MONITORING_SERVICE_OFFLINE -> Triple(
                R.string.status_monitoring_offline,
                R.color.status_offline_bg,
                R.color.status_offline_fg
            )
            ConnectionState.UNKNOWN -> Triple(
                R.string.status_unknown,
                R.color.status_unknown_bg,
                R.color.status_unknown_fg
            )
        }

        binding.connectionBadge.setText(labelRes)
        binding.connectionBadge.setTextColor(ContextCompat.getColor(ctx, fgRes))
        val bgDrawable = binding.connectionBadge.background.mutate()
        if (bgDrawable is GradientDrawable) {
            bgDrawable.setColor(ContextCompat.getColor(ctx, bgRes))
        }

        binding.tvLastSeen.text = if (snap.lastSeenMs != null) {
            val formatted = SimpleDateFormat("HH:mm:ss", Locale.getDefault())
                .format(Date(snap.lastSeenMs))
            getString(R.string.last_seen_prefix, formatted)
        } else {
            getString(R.string.last_seen_never)
        }

        binding.tvServiceStatus.text = getString(
            R.string.service_status_label,
            "${snap.monitoringServiceStatus} (${snap.statusDetail})"
        )
        binding.tvActiveCount.text = snap.activeConversations.toString()
        binding.tvAttentionCount.text = snap.attentionRequiredCount.toString()

        val compatStatus = snap.compatibility.overallStatus
        if (!compatStatus.equals("compatible", ignoreCase = true) ||
            snap.compatibility.warnings.isNotEmpty()
        ) {
            val detail = snap.compatibility.warnings.joinToString("; ")
                .ifBlank { "Check Antigravity adapter compatibility on laptop" }
            binding.tvCompatWarning.text = getString(R.string.compat_warning_prefix, compatStatus, detail)
            binding.tvCompatWarning.visibility = View.VISIBLE
        } else {
            binding.tvCompatWarning.visibility = View.GONE
        }
    }

    override fun onDestroyView() {
        super.onDestroyView()
        _binding = null
    }
}
