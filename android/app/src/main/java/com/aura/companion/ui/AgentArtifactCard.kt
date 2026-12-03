package com.aura.companion.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.List
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp

@Composable
internal fun AgentArtifactCard(artifact: UiAgentArtifact, downloading: String?, onSave: (String) -> Unit) {
    val colors = MaterialTheme.colorScheme
    val receipt = artifact.receipt
    val busy = receipt in setOf(ArtifactReceiptState.RECEIVING, ArtifactReceiptState.CHOOSING, ArtifactReceiptState.WRITING)
    val failed = receipt == ArtifactReceiptState.RECEIVE_FAILED || receipt == ArtifactReceiptState.SAVE_FAILED
    val status = when (receipt) {
        ArtifactReceiptState.AVAILABLE -> "待领取"
        ArtifactReceiptState.RECEIVING -> "正在接收并校验文件"
        ArtifactReceiptState.CHOOSING -> "传输校验通过，等待选择位置"
        ArtifactReceiptState.WRITING -> "传输校验通过，正在写入"
        ArtifactReceiptState.SAVED -> "已保存过 · 接收时已通过 SHA-256 校验"
        ArtifactReceiptState.RECEIVE_FAILED -> "接收或传输校验未完成"
        ArtifactReceiptState.SAVE_FAILED -> "传输校验通过，保存未完成"
    }
    LiquidSurface(Modifier.fillMaxWidth().testTag("agent-artifact"), shape = RoundedCornerShape(18.dp), prominent = true) {
        Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 14.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Icon(Icons.AutoMirrored.Filled.List, contentDescription = null, tint = colors.primary, modifier = Modifier.size(18.dp))
                Text("电脑交付文件 · " + attachmentSizeLabel(artifact.bytes),
                    style = MaterialTheme.typography.labelMedium, color = colors.onSurfaceVariant)
            }
            Text(artifact.name, style = MaterialTheme.typography.titleMedium, color = colors.onSurface)
            when (artifact.contentCheck) {
                "category_minutes_passed" -> Text("电脑已核对分类时长", style = MaterialTheme.typography.bodySmall, color = colors.primary)
                "category_minutes_failed" -> Text("电脑核对发现分类时长不符", style = MaterialTheme.typography.bodySmall, color = colors.error)
            }
            HorizontalDivider(color = colors.outlineVariant)
            BoxWithConstraints(Modifier.fillMaxWidth()) {
                val label: @Composable (Modifier) -> Unit = { modifier ->
                    Text(status, modifier.semantics { liveRegion = LiveRegionMode.Polite },
                        style = MaterialTheme.typography.bodySmall, color = if (failed) colors.error else colors.onSurfaceVariant)
                }
                val action: @Composable () -> Unit = {
                    if (busy) {
                        CircularProgressIndicator(Modifier.padding(12.dp).size(20.dp), strokeWidth = 2.dp)
                    } else {
                        FilledTonalButton(onClick = { onSave(artifact.reference) }, enabled = downloading == null,
                            colors = ButtonDefaults.filledTonalButtonColors(containerColor = colors.primaryContainer,
                                contentColor = colors.onPrimaryContainer),
                            modifier = Modifier.heightIn(min = 48.dp), contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp)) {
                            Text(when {
                                failed -> "重试"
                                receipt == ArtifactReceiptState.SAVED -> "再次保存"
                                else -> "保存"
                            })
                        }
                    }
                }
                if (receipt != ArtifactReceiptState.AVAILABLE && maxWidth < 220.dp * LocalDensity.current.fontScale) {
                    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        label(Modifier.fillMaxWidth())
                        Box(Modifier.align(Alignment.End)) { action() }
                    }
                } else Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                    label(Modifier.weight(1f))
                    action()
                }
            }
        }
    }
}

internal fun attachmentSizeLabel(bytes: Long): String = when {
    bytes < 1024 -> "$bytes B"
    bytes < 1024 * 1024 -> "${(bytes + 1023) / 1024} KB"
    else -> String.format(java.util.Locale.ROOT, "%.1f MB", bytes / (1024.0 * 1024.0))
}
