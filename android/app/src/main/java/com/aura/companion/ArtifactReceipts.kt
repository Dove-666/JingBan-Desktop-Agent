package com.aura.companion

import android.content.SharedPreferences
import com.aura.companion.data.AgentArtifact
import java.security.MessageDigest

/** Receipt for a successful past save, independent of the current SAF destination's existence. */
internal class ArtifactReceipts(private val preferences: SharedPreferences) {
    fun key(endpoint: String, conversation: String, file: AgentArtifact): String {
        val identity = listOf(endpoint, conversation, file.reference, file.sha256).joinToString("\u0000")
        return android.util.Base64.encodeToString(
            MessageDigest.getInstance("SHA-256").digest(identity.toByteArray(Charsets.UTF_8)),
            android.util.Base64.NO_WRAP or android.util.Base64.URL_SAFE
        )
    }

    fun saved(key: String): Boolean = preferences.getBoolean(key, false)
    fun markSaved(key: String): Boolean = preferences.edit().putBoolean(key, true).commit()
}
