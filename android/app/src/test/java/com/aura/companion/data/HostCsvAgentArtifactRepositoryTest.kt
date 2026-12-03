package com.aura.companion.data

import android.content.Context
import android.util.Base64
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.security.MessageDigest

/** Replays the unmodified artifact.list / artifact.get envelopes from the desktop host. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], manifest = Config.NONE)
class HostCsvAgentArtifactRepositoryTest {
    private class RecordedDesktop(val fixture: JSONObject) : RpcGateway {
        override val endpointId = "phone"
        override val connectionType = "direct"
        var lists = 0
        var gets = 0
        override suspend fun connect(ticket: String) = Unit
        override suspend fun close() = Unit

        private fun replay(record: String, method: String, params: JSONObject): JSONObject {
            val exchange = fixture.getJSONObject(record)
            val request = exchange.getJSONObject("request")
            assertEquals(method, request.getString("method"))
            val expected = request.getJSONObject("params")
            assertEquals(expected.keys().asSequence().toSet(), params.keys().asSequence().toSet())
            expected.keys().forEach { key -> assertEquals(expected.get(key).toString(), params.get(key).toString()) }
            return exchange.getJSONObject("response")
        }

        override suspend fun request(method: String, params: JSONObject, requestId: String): JSONObject {
            fun ok(result: JSONObject) = JSONObject().put("id", requestId).put("ok", true).put("result", result)
            return when (method) {
                "artifact.list" -> { lists++; replay("list", method, params) }
                "artifact.get" -> { gets++; replay("get", method, params) }
                "status" -> ok(JSONObject().put("protocol_version", 1)
                    .put("capabilities", JSONArray(listOf("artifact.list", "artifact.get"))))
                "sync.pull" -> ok(JSONObject().put("changes", JSONArray()).put("next_since", params.getLong("since")).put("has_more", false))
                "sync.snapshot" -> ok(JSONObject().put("items", JSONArray()).put("watermark", 0).put("has_more", false).put("next_cursor", ""))
                "image.list" -> ok(JSONObject().put("items", JSONArray()).put("has_more", false).put("next_offset", 0))
                else -> error("Unexpected RPC method: $method")
            }
        }
    }

    @Test fun reconnectListsThenDownloadsHostVerifiedStudyCsv() = runBlocking<Unit> {
        val fixture = javaClass.getResourceAsStream("/interop/host-study-csv.json")!!.bufferedReader(Charsets.UTF_8)
            .use { JSONObject(it.readText()) }
        val rpc = RecordedDesktop(fixture)
        val cid = fixture.getJSONObject("list").getJSONObject("request").getJSONObject("params").getString("conversation_id")
        val receipt = fixture.getJSONObject("receipt")
        val context = ApplicationProvider.getApplicationContext<Context>()
        val database = CompanionDatabase(context, null).apply {
            saveDevice(DeviceInfo("PC", "desktop", "public-ticket"), "phone")
            stageSnapshotPage(JSONObject().put("items", JSONArray()).put("watermark", 0).put("has_more", false).put("next_cursor", ""), true)
            createConversation(cid)
        }
        val vault = object : ApiConfigVault {
            override fun load(): DirectApiConfig? = null
            override fun save(config: DirectApiConfig) = Unit
            override fun clear() = Unit
        }
        val repo = AppRepository(context, rpc, database, vault)
        try {
            repo.reconnect()
            assertEquals(1, rpc.lists)
            assertEquals(0, rpc.gets)
            val listed = repo.state.value.agentArtifacts.single()
            assertEquals("category_minutes_passed", listed.contentCheck)
            assertEquals(receipt.getString("verified_reference"), listed.reference)
            assertEquals(187, receipt.getInt("total_minutes"))
            val downloaded = repo.downloadArtifact(cid, listed.reference)
            assertNotNull(downloaded)
            val file = downloaded!!.file
            try {
                val bytes = file.readBytes()
                assertArrayEquals("类别,分钟数\n阅读,60\n写作,82\n练习,45".toByteArray(Charsets.UTF_8), bytes)
                assertEquals(46L, file.length())
                val digest = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
                assertEquals("13e70339308a762cac38465c769d5b591b3a736c2f3216fcbd14d010e94c4f15", digest)
                assertEquals(listed.sha256, digest)
                assertEquals(1, rpc.gets)
                println("study_csv_received_base64=" + Base64.encodeToString(bytes, Base64.NO_WRAP))
            } finally {
                file.delete()
            }
        } finally {
            repo.close()
        }
    }
}
