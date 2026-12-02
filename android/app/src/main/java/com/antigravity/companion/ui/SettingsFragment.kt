package com.antigravity.companion.ui

import android.app.Activity
import android.content.Intent
import android.media.RingtoneManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.EditText
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.fragment.app.Fragment
import androidx.lifecycle.lifecycleScope
import com.antigravity.companion.CompanionApp
import com.antigravity.companion.databinding.FragmentSettingsBinding
import com.antigravity.companion.databinding.ItemCategorySettingBinding
import com.antigravity.companion.model.CategoryPreference
import com.antigravity.companion.model.NotificationCategory
import com.antigravity.companion.model.NotificationPriority
import com.antigravity.companion.model.QuietHoursConfig
import com.antigravity.companion.model.ServerConfig
import com.antigravity.companion.net.ApiResult
import com.antigravity.companion.net.AuthSigner
import com.antigravity.companion.net.TlsPinning
import com.antigravity.companion.notify.QuietHours
import com.antigravity.companion.service.CompanionForegroundService
import com.antigravity.companion.service.HeartbeatWorker
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class SettingsFragment : Fragment() {

    private var _binding: FragmentSettingsBinding? = null
    private val binding get() = _binding!!
    private lateinit var app: CompanionApp
    private var pendingRingtoneCategory: NotificationCategory? = null
    private val categoryBindings = mutableMapOf<NotificationCategory, ItemCategorySettingBinding>()

    private val ringtonePickerLauncher =
        registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
            val category = pendingRingtoneCategory ?: return@registerForActivityResult
            pendingRingtoneCategory = null
            if (result.resultCode != Activity.RESULT_OK) return@registerForActivityResult
            val data = result.data ?: return@registerForActivityResult
            val uri: Uri? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                data.getParcelableExtra(RingtoneManager.EXTRA_RINGTONE_PICKED_URI, Uri::class.java)
            } else {
                @Suppress("DEPRECATION")
                data.getParcelableExtra(RingtoneManager.EXTRA_RINGTONE_PICKED_URI)
            }
            val currentPrefs = app.appPreferences.value
            val currentCat = currentPrefs.categoryPref(category)
            val updatedCat = currentCat.copy(soundUri = uri?.toString())
            val nextPrefs = app.channelManager.updateCategoryChannel(currentPrefs, category, updatedCat)
            app.updateAppPreferences(nextPrefs)
            refreshCategoryCard(category, nextPrefs.categoryPref(category))
        }

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        _binding = FragmentSettingsBinding.inflate(inflater, container, false)
        return binding.root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        app = requireActivity().application as CompanionApp

        loadServerFields(app.preferencesStore.loadServerConfig())
        loadGlobalFilterFields()
        buildCategoryCards()

        binding.btnPastePairing.setOnClickListener { showPairingDialog() }
        binding.btnSaveConnect.setOnClickListener { saveAndConnect() }
        binding.btnTestConnection.setOnClickListener { testConnection() }
        binding.btnSyncPrefs.setOnClickListener { saveGlobalFiltersAndSyncRemote() }

        binding.swRecoverableErrors.setOnCheckedChangeListener { _, isChecked ->
            val updated = app.appPreferences.value.copy(notifyRecoverableErrors = isChecked)
            app.updateAppPreferences(updated)
        }
        binding.swNotifySubagents.setOnCheckedChangeListener { _, isChecked ->
            val updated = app.appPreferences.value.copy(notifySubagents = isChecked)
            app.updateAppPreferences(updated)
        }
        binding.swQuietHours.setOnCheckedChangeListener { _, isChecked ->
            saveQuietHoursFromInputs(isChecked)
        }
    }

    private fun loadServerFields(cfg: ServerConfig) {
        binding.etServerUrl.setText(cfg.serverUrl)
        binding.etAuthToken.setText(cfg.authToken)
        binding.etHmacSecret.setText(cfg.hmacSecret)
        binding.etCertSha256.setText(cfg.certSha256)
    }

    private fun readServerFields(): ServerConfig {
        return ServerConfig(
            serverUrl = binding.etServerUrl.text?.toString().orEmpty().trim(),
            authToken = binding.etAuthToken.text?.toString().orEmpty().trim(),
            hmacSecret = binding.etHmacSecret.text?.toString().orEmpty().trim(),
            certSha256 = TlsPinning.normalizeSha256(binding.etCertSha256.text?.toString().orEmpty())
        )
    }

    private fun loadGlobalFilterFields() {
        val prefs = app.appPreferences.value
        binding.swRecoverableErrors.isChecked = prefs.notifyRecoverableErrors
        binding.swNotifySubagents.isChecked = prefs.notifySubagents
        binding.swQuietHours.isChecked = prefs.quietHours.enabled
        binding.etQuietStart.setText(prefs.quietHours.startHhmm)
        binding.etQuietEnd.setText(prefs.quietHours.endHhmm)
    }

    private fun saveQuietHoursFromInputs(enabled: Boolean): Boolean {
        val start = binding.etQuietStart.text?.toString()?.trim().orEmpty().ifBlank { "22:00" }
        val end = binding.etQuietEnd.text?.toString()?.trim().orEmpty().ifBlank { "07:00" }
        if (!QuietHours.isValidHhmm(start) || !QuietHours.isValidHhmm(end)) {
            Toast.makeText(requireContext(), "Quiet hours must be HH:MM (00:00–23:59)", Toast.LENGTH_SHORT).show()
            return false
        }
        val updated = app.appPreferences.value.copy(
            quietHours = QuietHoursConfig(enabled = enabled, startHhmm = start, endHhmm = end)
        )
        app.updateAppPreferences(updated)
        return true
    }

    private fun showPairingDialog() {
        val input = EditText(requireContext()).apply {
            hint = "{\"server_url\":\"https://...\",\"auth_token\":\"...\",\"hmac_secret\":\"...\"}"
            minLines = 4
        }
        AlertDialog.Builder(requireContext())
            .setTitle("Paste Pairing JSON")
            .setView(input)
            .setPositiveButton("Import") { _, _ ->
                try {
                    val parsed = ServerConfig.fromPairingJson(input.text.toString())
                    loadServerFields(parsed)
                    Toast.makeText(requireContext(), "Pairing JSON imported", Toast.LENGTH_SHORT).show()
                } catch (e: Exception) {
                    Toast.makeText(requireContext(), "Invalid pairing JSON: ${e.message}", Toast.LENGTH_LONG).show()
                }
            }
            .setNegativeButton(android.R.string.cancel, null)
            .show()
    }

    private fun saveAndConnect() {
        val cfg = readServerFields()
        if (!cfg.isConfigured) {
            Toast.makeText(requireContext(), "Server URL, Bearer token, and HMAC secret are required", Toast.LENGTH_SHORT).show()
            return
        }
        if (!AuthSigner.isTransportAllowed(cfg.normalizedBaseUrl())) {
            Toast.makeText(requireContext(), "Cleartext http:// is only allowed for Tailscale/LAN/localhost", Toast.LENGTH_LONG).show()
            return
        }
        if (cfg.certSha256.isNotEmpty() && !TlsPinning.isValidSha256Hex(cfg.certSha256)) {
            Toast.makeText(requireContext(), "Cert SHA-256 must be 64 hex chars", Toast.LENGTH_LONG).show()
            return
        }
        app.updateServerConfig(cfg)
        HeartbeatWorker.schedulePeriodic(requireContext())
        CompanionForegroundService.startOrReconfigure(requireContext())
        Toast.makeText(requireContext(), "Saved & connecting...", Toast.LENGTH_SHORT).show()
    }

    private fun testConnection() {
        val cfg = readServerFields()
        binding.tvConnectionTestResult.visibility = View.VISIBLE
        binding.tvConnectionTestResult.text = "Testing connection..."
        binding.btnTestConnection.isEnabled = false

        viewLifecycleOwner.lifecycleScope.launch {
            val resultText = withContext(Dispatchers.IO) {
                val health = app.apiClient.getHealth(cfg)
                if (health is ApiResult.Failure) {
                    return@withContext "Health check failed: ${health.message}"
                }
                val status = app.apiClient.getStatus(cfg)
                when (status) {
                    is ApiResult.Success ->
                        "Success! Service=${status.data.serviceStatus}, Active=${status.data.activeCount}, Compat=${status.data.compatibility.overallStatus}"
                    is ApiResult.Failure ->
                        "Health OK, auth check failed: ${status.message}"
                }
            }
            _binding?.let {
                it.tvConnectionTestResult.text = resultText
                it.btnTestConnection.isEnabled = true
            }
        }
    }

    private fun saveGlobalFiltersAndSyncRemote() {
        if (!saveQuietHoursFromInputs(binding.swQuietHours.isChecked)) return
        val cfg = readServerFields()
        if (!cfg.isConfigured) {
            Toast.makeText(requireContext(), "Saved locally (pair laptop to sync remotely)", Toast.LENGTH_SHORT).show()
            return
        }
        val prefs = app.appPreferences.value
        viewLifecycleOwner.lifecycleScope.launch {
            val msg = withContext(Dispatchers.IO) {
                when (val res = app.apiClient.putPreferences(cfg, prefs)) {
                    is ApiResult.Success -> "Preferences synced to laptop"
                    is ApiResult.Failure -> "Saved locally; remote sync failed: ${res.message}"
                }
            }
            Toast.makeText(requireContext(), msg, Toast.LENGTH_SHORT).show()
        }
    }

    private fun buildCategoryCards() {
        binding.categoriesContainer.removeAllViews()
        categoryBindings.clear()
        val inflater = LayoutInflater.from(requireContext())
        val priorities = NotificationPriority.entries.map { it.label }

        for (category in NotificationCategory.entries) {
            val card = ItemCategorySettingBinding.inflate(inflater, binding.categoriesContainer, false)
            categoryBindings[category] = card

            card.swCategoryEnabled.text = category.displayName
            card.tvCategoryDesc.text = category.description
            card.spCategoryPriority.adapter = ArrayAdapter(
                requireContext(),
                android.R.layout.simple_spinner_dropdown_item,
                priorities
            )

            refreshCategoryCard(category, app.appPreferences.value.categoryPref(category))

            card.swCategoryEnabled.setOnCheckedChangeListener { _, isChecked ->
                updateCategoryPref(category) { it.copy(enabled = isChecked) }
            }
            card.swCategorySilent.setOnCheckedChangeListener { _, isChecked ->
                updateCategoryPref(category) { it.copy(silent = isChecked) }
            }
            card.swCategoryVibration.setOnCheckedChangeListener { _, isChecked ->
                updateCategoryPref(category) { it.copy(vibrationEnabled = isChecked) }
            }
            card.swCategoryFlash.setOnCheckedChangeListener { _, isChecked ->
                updateCategoryPref(category) { it.copy(flashLedEnabled = isChecked) }
            }
            card.spCategoryPriority.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(parent: AdapterView<*>?, v: View?, pos: Int, id: Long) {
                    val chosen = NotificationPriority.entries[pos]
                    val current = app.appPreferences.value.categoryPref(category)
                    if (current.priority != chosen) {
                        updateCategoryPref(category) { it.copy(priority = chosen) }
                    }
                }

                override fun onNothingSelected(parent: AdapterView<*>?) {}
            }

            card.btnPickSound.setOnClickListener {
                pendingRingtoneCategory = category
                val existingUri = app.appPreferences.value.categoryPref(category).soundUri?.let { Uri.parse(it) }
                val intent = Intent(RingtoneManager.ACTION_RINGTONE_PICKER).apply {
                    putExtra(RingtoneManager.EXTRA_RINGTONE_TYPE, RingtoneManager.TYPE_NOTIFICATION)
                    putExtra(RingtoneManager.EXTRA_RINGTONE_SHOW_DEFAULT, true)
                    putExtra(RingtoneManager.EXTRA_RINGTONE_SHOW_SILENT, true)
                    if (existingUri != null) {
                        putExtra(RingtoneManager.EXTRA_RINGTONE_EXISTING_URI, existingUri)
                    }
                }
                ringtonePickerLauncher.launch(intent)
            }

            card.btnOsChannel.setOnClickListener {
                val channelId = app.channelManager.channelIdFor(app.appPreferences.value, category)
                startActivity(app.channelManager.buildChannelSettingsIntent(channelId))
            }

            binding.categoriesContainer.addView(card.root)
        }
    }

    private fun updateCategoryPref(
        category: NotificationCategory,
        transform: (CategoryPreference) -> CategoryPreference
    ) {
        val currentPrefs = app.appPreferences.value
        val currentCat = currentPrefs.categoryPref(category)
        val candidate = transform(currentCat)
        if (candidate == currentCat) return
        val nextPrefs = app.channelManager.updateCategoryChannel(currentPrefs, category, candidate)
        app.updateAppPreferences(nextPrefs)
        refreshCategoryCard(category, nextPrefs.categoryPref(category))
    }

    private fun refreshCategoryCard(category: NotificationCategory, pref: CategoryPreference) {
        val card = categoryBindings[category] ?: return
        card.swCategoryEnabled.isChecked = pref.enabled
        card.swCategorySilent.isChecked = pref.silent
        card.swCategoryVibration.isChecked = pref.vibrationEnabled
        card.swCategoryFlash.isChecked = pref.flashLedEnabled
        val prioIdx = NotificationPriority.entries.indexOf(pref.priority).coerceAtLeast(0)
        if (card.spCategoryPriority.selectedItemPosition != prioIdx) {
            card.spCategoryPriority.setSelection(prioIdx)
        }
        val soundLabel = if (pref.soundUri.isNullOrBlank()) "Default system sound" else pref.soundUri
        card.tvSoundSummary.text = "Sound: $soundLabel (Channel v${pref.channelVersion})"
    }

    override fun onDestroyView() {
        super.onDestroyView()
        categoryBindings.clear()
        _binding = null
    }
}
