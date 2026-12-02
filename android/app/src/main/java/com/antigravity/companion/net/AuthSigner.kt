package com.antigravity.companion.net

import java.net.URI
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

object AuthSigner {

    const val EMPTY_BODY_SHA256 =
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    const val HEADER_AUTHORIZATION = "Authorization"
    const val HEADER_TIMESTAMP = "X-Timestamp"
    const val HEADER_SIGNATURE = "X-Signature"
    const val WS_EVENTS_PATH = "/ws/v1/events"

    fun sha256Hex(bytes: ByteArray): String {
        if (bytes.isEmpty()) return EMPTY_BODY_SHA256
        val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
        return digest.toHexLower()
    }

    fun buildCanonicalString(
        timestampSec: Long,
        method: String,
        path: String,
        bodySha256Hex: String
    ): String {
        val cleanPath = path.substringBefore('?')
        val normalizedPath = if (cleanPath.startsWith("/")) cleanPath else "/$cleanPath"
        return "$timestampSec\n${method.uppercase()}\n$normalizedPath\n${bodySha256Hex.lowercase()}"
    }

    fun signHmacSha256Hex(hmacSecret: String, canonical: String): String {
        val mac = Mac.getInstance("HmacSHA256")
        val secretKey = SecretKeySpec(hmacSecret.toByteArray(StandardCharsets.UTF_8), "HmacSHA256")
        mac.init(secretKey)
        val raw = mac.doFinal(canonical.toByteArray(StandardCharsets.UTF_8))
        return raw.toHexLower()
    }

    fun signHeaders(
        authToken: String,
        hmacSecret: String,
        method: String,
        path: String,
        body: ByteArray = ByteArray(0),
        timestampSec: Long = System.currentTimeMillis() / 1000L
    ): Map<String, String> {
        val bodyHash = sha256Hex(body)
        val canonical = buildCanonicalString(timestampSec, method, path, bodyHash)
        val signature = signHmacSha256Hex(hmacSecret, canonical)
        return linkedMapOf(
            HEADER_AUTHORIZATION to "Bearer $authToken",
            HEADER_TIMESTAMP to timestampSec.toString(),
            HEADER_SIGNATURE to signature
        )
    }

    fun signWebSocketUpgradeHeaders(
        authToken: String,
        hmacSecret: String,
        timestampSec: Long = System.currentTimeMillis() / 1000L
    ): Map<String, String> {
        return signHeaders(
            authToken = authToken,
            hmacSecret = hmacSecret,
            method = "GET",
            path = WS_EVENTS_PATH,
            body = ByteArray(0),
            timestampSec = timestampSec
        )
    }

    fun toWebSocketUrl(baseUrl: String): String {
        val trimmed = baseUrl.trim().trimEnd('/')
        val wsBase = when {
            trimmed.startsWith("https://", ignoreCase = true) ->
                "wss://" + trimmed.substring("https://".length)
            trimmed.startsWith("http://", ignoreCase = true) ->
                "ws://" + trimmed.substring("http://".length)
            trimmed.startsWith("wss://", ignoreCase = true) ||
                trimmed.startsWith("ws://", ignoreCase = true) -> trimmed
            else -> "wss://$trimmed"
        }
        return "$wsBase$WS_EVENTS_PATH"
    }

    fun isTransportAllowed(urlString: String): Boolean {
        val uri = try {
            URI(urlString.trim())
        } catch (_: Exception) {
            return false
        }
        val scheme = uri.scheme?.lowercase() ?: return false
        if (scheme == "https" || scheme == "wss") return !uri.host.isNullOrBlank()
        if (scheme != "http" && scheme != "ws") return false
        val host = uri.host?.lowercase()?.trim('[', ']') ?: return false
        return isPrivateOrTailscaleHost(host)
    }

    fun isPrivateOrTailscaleHost(host: String): Boolean {
        val h = host.lowercase().trim()
        if (h == "localhost" || h == "127.0.0.1" || h == "::1" || h == "10.0.2.2") {
            return true
        }
        if (h.endsWith(".ts.net") || h.endsWith(".local")) {
            return true
        }
        val octets = parseIpv4(h) ?: return false
        val a = octets[0]
        val b = octets[1]
        // 127.0.0.0/8 loopback
        if (a == 127) return true
        // 10.0.0.0/8 RFC1918
        if (a == 10) return true
        // 192.168.0.0/16 RFC1918
        if (a == 192 && b == 168) return true
        // 172.16.0.0/12 RFC1918
        if (a == 172 && b in 16..31) return true
        // 100.64.0.0/10 Tailscale CGNAT
        if (a == 100 && b in 64..127) return true
        return false
    }

    private fun parseIpv4(host: String): IntArray? {
        val parts = host.split('.')
        if (parts.size != 4) return null
        val out = IntArray(4)
        for (i in 0 until 4) {
            val v = parts[i].toIntOrNull() ?: return null
            if (v !in 0..255) return null
            out[i] = v
        }
        return out
    }

    internal fun ByteArray.toHexLower(): String {
        val hexChars = CharArray(size * 2)
        val digits = "0123456789abcdef"
        for (i in indices) {
            val v = this[i].toInt() and 0xFF
            hexChars[i * 2] = digits[v ushr 4]
            hexChars[i * 2 + 1] = digits[v and 0x0F]
        }
        return String(hexChars)
    }
}
