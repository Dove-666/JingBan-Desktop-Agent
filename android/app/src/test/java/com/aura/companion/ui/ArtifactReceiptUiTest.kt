package com.aura.companion.ui

import android.graphics.Bitmap
import android.graphics.Canvas
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.*
import androidx.compose.material3.Surface
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.mutableStateOf
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.dp
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import java.io.File

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35], qualifiers = "w390dp-h760dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ArtifactReceiptUiTest {
    @get:Rule val compose = createAndroidComposeRule<ComponentActivity>()
    private val file = UiAgentArtifact("file", "本周学习活动汇总.csv", 2180)

    @Test fun fullConversationKeepsTheTaskResultDeliveryAndComposerTogether() {
        val conversation = "class-review"
        val answer = "class-answer"
        val state = UiState(paired = true, desktopName = "学习电脑", connection = ConnectionState.CONNECTED,
            sync = SyncState.READY, conversations = listOf(UiConversation(conversation, "本周学习活动汇总")),
            selectedConversationId = conversation, desktopAgentMode = true, desktopTaskAvailable = true,
            messages = listOf(UiMessage("class-request", MessageRole.USER, "把学习活动按类别汇总，生成一份表格。"),
                UiMessage(answer, MessageRole.ASSISTANT, "分类汇总已生成，可以保存到手机。",
                    desktopAgent = true, execution = UiExecution("completed", "2026-12-02T12:00:00Z", 6200L,
                        listOf(UiExecutionStep("read", "tool", "读取文档", "completed", 1100),
                            UiExecutionStep("file", "tool", "验收输出结果", "completed", 5800))))),
            agentArtifacts = listOf(file.copy(messageId = answer, contentCheck = "category_minutes_passed")))
        val live = mutableStateOf(state)
        var reconnects = 0
        val actions = object : PhoneAttachmentUiTest.QuietActions() {
            override fun reconnect() { reconnects++ }
        }
        compose.setContent { AuraApp(live.value, actions) }
        compose.onNodeWithText("任务已完成", substring = true).assertIsDisplayed()
        compose.onNodeWithText(file.name).assertIsDisplayed()
        compose.onNodeWithText("待领取").assertIsDisplayed()
        compose.onNodeWithContentDescription("消息内容").assertIsDisplayed()
        capture("conversation-light")
        compose.runOnIdle { live.value = state.copy(connection = ConnectionState.DISCONNECTED, agentArtifacts = emptyList()) }
        compose.onNodeWithText(file.name).assertDoesNotExist()
        compose.onNodeWithText("连接电脑后可刷新交付文件").assertIsDisplayed()
        compose.onNodeWithText("重新连接").performClick()
        assertEquals(1, reconnects)
        compose.runOnIdle { live.value = state }
        compose.onNodeWithText("待领取").assertIsDisplayed()
        compose.onNodeWithText("连接电脑后可刷新交付文件").assertDoesNotExist()
    }

    @Test fun oldHostAndExplicitReceiveSaveAndFailureStates() {
        val state = mutableStateOf(file)
        var saveRequests = 0
        compose.setContent { AuraTheme { Surface(Modifier.fillMaxSize()) {
            Box(Modifier.padding(16.dp)) { AgentArtifactCard(state.value, null) { saveRequests++ } }
        } } }
        compose.onNodeWithText("待领取").assertIsDisplayed()
        compose.onNodeWithText("电脑已核对分类时长").assertDoesNotExist()
        compose.onNodeWithText("保存").performClick()
        assertEquals(1, saveRequests)
        compose.runOnIdle { state.value = file.copy(contentCheck = "category_minutes_passed") }
        compose.onNodeWithText("电脑已核对分类时长").assertIsDisplayed()
        capture("light-available")
        for ((phase, label) in listOf(ArtifactReceiptState.RECEIVING to "正在接收并校验文件",
            ArtifactReceiptState.CHOOSING to "传输校验通过，等待选择位置",
            ArtifactReceiptState.WRITING to "传输校验通过，正在写入")) {
            compose.runOnIdle { state.value = file.copy(receipt = phase) }
            compose.onNodeWithText(label).assertIsDisplayed()
            compose.onNodeWithText("保存").assertDoesNotExist()
        }
        compose.runOnIdle { state.value = file.copy(receipt = ArtifactReceiptState.SAVE_FAILED) }
        compose.onNodeWithText("传输校验通过，保存未完成").assertIsDisplayed()
        compose.onNodeWithText("重试").performClick()
        assertEquals(2, saveRequests)
    }

    @Test @Config(qualifiers = "w320dp-h640dp-mdpi")
    fun narrowLargeTypeHasRoomForTheReceiptAndAnotherSave() {
        compose.setContent {
            CompositionLocalProvider(LocalDensity provides Density(LocalDensity.current.density, 1.6f)) {
                AuraTheme { Surface(Modifier.fillMaxSize()) { Box(Modifier.padding(16.dp)) {
                    AgentArtifactCard(file.copy(receipt = ArtifactReceiptState.SAVED,
                        contentCheck = "category_minutes_passed"), null) {}
                } } }
            }
        }
        compose.onNodeWithText("已保存过", substring = true).assertIsDisplayed()
        compose.onNodeWithText("再次保存").assertHeightIsAtLeast(48.dp).assertIsDisplayed()
        capture("narrow-large-type")
    }

    @Test @Config(qualifiers = "w740dp-h360dp-land-mdpi")
    fun darkLandscapeKeepsHostMismatchVisibleAlongsideTransferFailure() {
        compose.setContent { AuraTheme(ThemeMode.DARK) { Surface(Modifier.fillMaxSize()) {
            Box(Modifier.widthIn(max = 560.dp).padding(16.dp)) {
                AgentArtifactCard(file.copy(contentCheck = "category_minutes_failed",
                    receipt = ArtifactReceiptState.RECEIVE_FAILED), null) {}
            }
        } } }
        compose.onNodeWithText("电脑核对发现分类时长不符").assertIsDisplayed()
        compose.onNodeWithText("接收或传输校验未完成").assertIsDisplayed()
        compose.onNodeWithText("重试").assertIsDisplayed()
        capture("dark-landscape-failure")
    }

    private fun capture(name: String) {
        val card = compose.onNodeWithTag("agent-artifact").fetchSemanticsNode().boundsInRoot
        assertTrue(card.width > 200 && card.height > 80)
        compose.runOnIdle {
            val view = compose.activity.window.decorView
            val image = Bitmap.createBitmap(view.width, view.height, Bitmap.Config.ARGB_8888)
            view.draw(Canvas(image))
            val colors = mutableSetOf<Int>()
            for (y in 0 until image.height step 3) for (x in 0 until image.width step 3) colors += image.getPixel(x, y)
            assertTrue("Expected painted card", colors.size > 30)
            val output = File("../../artifacts/qa-final-assist/android-ui/$name.png").canonicalFile
            output.parentFile!!.mkdirs()
            output.outputStream().use { assertTrue(image.compress(Bitmap.CompressFormat.PNG, 100, it)) }
            image.recycle()
        }
    }
}
