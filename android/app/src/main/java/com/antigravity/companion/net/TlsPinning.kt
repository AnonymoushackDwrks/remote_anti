package com.antigravity.companion.net

import okhttp3.OkHttpClient
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLPeerUnverifiedException
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

object TlsPinning {

    fun normalizeSha256(fingerprint: String): String {
        return fingerprint.replace(":", "").replace(" ", "").trim().lowercase()
    }

    fun isValidSha256Hex(normalized: String): Boolean {
        return normalized.length == 64 && normalized.all { it in '0'..'9' || it in 'a'..'f' }
    }

    fun leafCertSha256Hex(cert: X509Certificate): String {
        return AuthSigner.sha256Hex(cert.encoded)
    }

    fun applyTlsPinning(builder: OkHttpClient.Builder, certSha256: String): OkHttpClient.Builder {
        val normalizedPin = normalizeSha256(certSha256)
        if (normalizedPin.isEmpty()) {
            return builder
        }
        require(isValidSha256Hex(normalizedPin)) {
            "cert_sha256 must be a 64-character SHA-256 hex fingerprint"
        }

        val expectedBytes = hexToBytes(normalizedPin)
        val trustManager = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                throw CertificateException("Client certificates are not used")
            }

            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                if (chain.isNullOrEmpty()) {
                    throw CertificateException("Empty server certificate chain")
                }
                val leaf = chain[0]
                val actualBytes = MessageDigest.getInstance("SHA-256").digest(leaf.encoded)
                if (!MessageDigest.isEqual(expectedBytes, actualBytes)) {
                    throw CertificateException(
                        "Server leaf certificate SHA-256 mismatch (expected $normalizedPin)"
                    )
                }
            }

            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
        }

        val sslContext = SSLContext.getInstance("TLS")
        sslContext.init(null, arrayOf<TrustManager>(trustManager), SecureRandom())

        val hostnameVerifier = HostnameVerifier { _, session ->
            try {
                val peerCerts = session.peerCertificates
                val leaf = peerCerts.firstOrNull() as? X509Certificate ?: return@HostnameVerifier false
                val actualBytes = MessageDigest.getInstance("SHA-256").digest(leaf.encoded)
                MessageDigest.isEqual(expectedBytes, actualBytes)
            } catch (_: SSLPeerUnverifiedException) {
                false
            } catch (_: Exception) {
                false
            }
        }

        return builder
            .sslSocketFactory(sslContext.socketFactory, trustManager)
            .hostnameVerifier(hostnameVerifier)
    }

    private fun hexToBytes(hex: String): ByteArray {
        val out = ByteArray(hex.length / 2)
        for (i in out.indices) {
            val hi = Character.digit(hex[i * 2], 16)
            val lo = Character.digit(hex[i * 2 + 1], 16)
            out[i] = ((hi shl 4) or lo).toByte()
        }
        return out
    }
}
