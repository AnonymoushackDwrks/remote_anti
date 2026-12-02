package com.antigravity.companion

import com.antigravity.companion.net.AuthSigner
import com.antigravity.companion.net.TlsPinning
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.charset.StandardCharsets

class AuthSignerTest {

    @Test
    fun `empty body sha256 matches RFC constant`() {
        assertEquals(
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            AuthSigner.sha256Hex(ByteArray(0))
        )
    }

    @Test
    fun `websocket upgrade signing matches python hmac sha256 vector`() {
        val headers = AuthSigner.signWebSocketUpgradeHeaders(
            authToken = "bearer-tok-123",
            hmacSecret = "test-hmac-secret",
            timestampSec = 1_700_000_000L
        )
        assertEquals("Bearer bearer-tok-123", headers[AuthSigner.HEADER_AUTHORIZATION])
        assertEquals("1700000000", headers[AuthSigner.HEADER_TIMESTAMP])
        assertEquals(
            "6b34ebf3b07be2732e286836007ec9b42afc1bcdc8802eb15995440bd78464f9",
            headers[AuthSigner.HEADER_SIGNATURE]
        )
    }

    @Test
    fun `post body signing matches python hmac sha256 vector`() {
        val body = """{"hello":"world"}""".toByteArray(StandardCharsets.UTF_8)
        assertEquals(
            "93a23971a914e5eacbf0a8d25154cda309c3c1c72fbb9914d47c60f3cb681588",
            AuthSigner.sha256Hex(body)
        )
        val headers = AuthSigner.signHeaders(
            authToken = "tok",
            hmacSecret = "test-hmac-secret",
            method = "POST",
            path = "/api/v1/notifications/n1/ack",
            body = body,
            timestampSec = 1_700_000_005L
        )
        assertEquals(
            "7ac81d662446a822c266d3bb1285130c432c9f617b434d6aff7da0a9802a6b73",
            headers[AuthSigner.HEADER_SIGNATURE]
        )
    }

    @Test
    fun `transport policy enforces https or private tailscale lan cleartext`() {
        assertTrue(AuthSigner.isTransportAllowed("https://example.com:8443"))
        assertTrue(AuthSigner.isTransportAllowed("wss://laptop.tail123.ts.net/ws/v1/events"))
        assertTrue(AuthSigner.isTransportAllowed("http://127.0.0.1:8765"))
        assertTrue(AuthSigner.isTransportAllowed("http://100.100.50.10:8765"))
        assertTrue(AuthSigner.isTransportAllowed("http://192.168.1.42:8765"))
        assertTrue(AuthSigner.isTransportAllowed("http://10.0.0.5:8765"))
        assertFalse(AuthSigner.isTransportAllowed("http://8.8.8.8:8765"))
        assertFalse(AuthSigner.isTransportAllowed("ws://public.example.org/ws/v1/events"))
    }

    @Test
    fun `tls fingerprint normalization handles colons and case`() {
        val raw = "AA:BB:CC:DD:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB"
        val normalized = TlsPinning.normalizeSha256(raw)
        assertEquals(64, normalized.length)
        assertTrue(TlsPinning.isValidSha256Hex(normalized))
    }

    @Test
    fun `canonical string and signing strip query parameters from path`() {
        val canonicalWithoutQuery = AuthSigner.buildCanonicalString(
            timestampSec = 1_700_000_010L,
            method = "GET",
            path = "/api/v1/notifications",
            bodySha256Hex = AuthSigner.EMPTY_BODY_SHA256
        )
        val canonicalWithQuery = AuthSigner.buildCanonicalString(
            timestampSec = 1_700_000_010L,
            method = "GET",
            path = "/api/v1/notifications?since=2026-12-02T00:00:00Z&limit=100",
            bodySha256Hex = AuthSigner.EMPTY_BODY_SHA256
        )
        assertEquals(canonicalWithoutQuery, canonicalWithQuery)

        val headersClean = AuthSigner.signHeaders(
            authToken = "tok",
            hmacSecret = "test-hmac-secret",
            method = "get",
            path = "/api/v1/notifications",
            timestampSec = 1_700_000_010L
        )
        val headersWithQuery = AuthSigner.signHeaders(
            authToken = "tok",
            hmacSecret = "test-hmac-secret",
            method = "GET",
            path = "api/v1/notifications?since=2026-12-02T00:00:00Z",
            timestampSec = 1_700_000_010L
        )
        assertEquals(headersClean[AuthSigner.HEADER_SIGNATURE], headersWithQuery[AuthSigner.HEADER_SIGNATURE])
    }
}
