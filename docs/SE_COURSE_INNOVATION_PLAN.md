# 鲸伴 AURA 课程大作业高分改造与创新规划指南

> **适用课程题目**：基于多模态大模型与情境感知的主动交互式桌面智能体系统
> **编制基线**：基于当前仓库架构与文档现状（Windows `1.1.1` / Android `1.21.1`，DeepSeek Harness SDK `0.2.2-rc.3`）
> **文档定位**：面向软件工程课程大作业评审、系统迭代与答辩演示的「增 / 改 / 删」可执行改造方案。

---

## 一、项目现状总评与软工答辩视角诊断

### 1.1 已有工程底座优势

当前项目已具备远超常规课程作业的跨端整合度、异步可靠性设计与隐私安全意识：

- **多端协同形态完整**：桌面宿主（Python + PySide6）、现代聊天前端（React + TypeScript / Qt WebChannel）、Android 伴侣（Kotlin + Jetpack Compose）及 Edge/Chrome 划词扩展（[browser-extension/whale-ask](../browser-extension/whale-ask/README.md)）。
- **加密跨端通信与持久化**：基于 `iroh`（QUIC + `aura-remote/1` 协议）的点对点加密传输、Windows 凭据管理器私钥隔离、SQLite WAL 事务归档与分块 SHA256 文件交付。
- **Agent 运行时与权限治理**：已从旧版重构为官方 DeepSeek Harness SDK 与 `dsh-cua-windows` 原生操作，并通过 [approval-policy.mjs](../agent_backend/deepseek_harness/approval-policy.mjs) 实现了三级操作权限控制。
- **本地感知安全护栏与细腻表现**：[screen_observer.py](../desktop_pet/perception/screen_observer.py) 实现进程/关键词过滤、遮挡裁剪与防自我观察；[eye_tracking.py](../desktop_pet/eye_tracking.py) 与 [part_interaction.py](../desktop_pet/part_interaction.py) 实现了平滑视线跟随与耳尾点击物理回弹。

### 1.2 实测仓库资产分布现状

依据当前仓库 `git ls-files` 统计，源码、资产与文档分布如下：

| 目录 / 模块 | 追踪文件数 | 当前定位与状态 |
| --- | ---: | --- |
| `美术资产/` | 1,259 | Photoshop 原始工程、诊断截图与过程帧，占仓库噪音最大比例 |
| `assets/` | 1,188 | 运行时角色立绘、分层表情、序列帧与本地棋类引擎资源 |
| `tests/` | 437 | 覆盖感知、记忆、会话、远程协议与界面交互的测试集 |
| `agent_backend/` | 174 | 其中 `deepseek_harness/` 30 项（现行）；`nanobot/` 109 项与 `ui_tars/` 35 项（已废弃） |
| `desktop_pet/` | 166 | 宿主核心（根目录 53、`agents/` 30、`ui/` 29、`remote/` 13、`perception/` 12、`games/` 10、`memory/` 8、`conversations/` 6、`selection/` 3、`_vendor/` 2） |
| `android/` | 144+ | Kotlin Jetpack Compose 伴侣端代码与测试 |
| `tools/` | 127 | 打包脚本、诊断工具与大量一次性带日期 QA 脚本 |
| `docs/` | 89 | 现行说明与几十份带日期的历史过程 QA 文档混放 |
| `third_party/` | 81 | DeepSeek Harness CUA、Node 运行时及第三方许可证 |
| `frontend/` | 27 | React + TypeScript 聊天视图 |
| `browser-extension/` | 10 | 「问问鲸鱼娘」网页划词扩展 |
| `benchmarks/` | 4 | 任务评测目录（目前仅覆盖 Agent 任务，缺少感知决策评测） |

### 1.3 软工高分评审中的 3 个核心扣分隐患

尽管工程体量可观，但对照课程题目与软件工程评分标准，当前存在 3 个“高工程量、低创新得分”的隐患：

1. **题目核心闭环断成两截**
   「情境感知（屏幕/摄像头 → 吐气泡评论）」与「电脑 Agent（用户手动切模式 → 调 DeepSeek Harness 执行）」之间没有连接通路。[proactive_agent.py](../desktop_pet/perception/proactive_agent.py) 的决策只有 `quiet / expression / motion / speak`，[context_analyzer.py](../desktop_pet/perception/context_analyzer.py) 明确禁止任何操作意图；即使感知到了编译报错或待整理文档，也无法向用户发起可执行提案。同时屏幕与摄像头两路仅靠 `other_visual_controller` 互斥抢配额，缺少双模态信息融合。
2. **核心自研算法深度偏薄、缺少消融论证**
   Agent 循环依赖官方 DSH、长期记忆依赖 Mem0、远程组网依赖 iroh；而最能体现“情境感知与主动交互”自研创新点的 [proactive_agent.py](../desktop_pet/perception/proactive_agent.py)（113 行静态 `if-else` 阈值）和 [change_detector.py](../desktop_pet/perception/change_detector.py)（64×36 RGB 平均绝对像素差 + 精确 SHA256）偏朴素，缺少连续上下文建模、用户反馈自适应机制及可量化的消融对比实验。
3. **历史包袱重、主线焦点被稀释**
   仓库仍留存 **144 个已退出运行链路的旧后端文件**（`nanobot` 109 + `ui_tars` 35）、**1,259 个美术中间稿**、**89 份新旧混杂的文档**（部分现行文档还存在参数口径冲突），以及与主线弱相关的象棋/五子棋模块，评审时容易被质疑“需求范围蔓延（Scope Creep）”或“架构治理不彻底”。

---

## 二、演进架构蓝图

通过本次「增、改、删」改造，将现状**两条割裂的链路**重构为**“感知—记忆—决策—提案—审批—执行—反馈”统一闭环**：

```mermaid
flowchart TD
    subgraph OldArch["现状架构：两条割裂链路"]
        O1["屏幕或摄像头观察 (ScreenObserver / CameraObserver)"] --> O2["简单像素差分 (64x36 MAD)"]
        O2 --> O3["单帧 VLM 分析"]
        O3 --> O4["静态阈值决策 (speak / motion / quiet)"]
        O4 --> O5["桌面气泡展示 (无法衔接任务)"]
        O6["用户手动切换电脑 Agent"] --> O7["DeepSeek Harness + CUA 执行"]
    end

    subgraph NewArch["目标架构：主动交互式桌面智能体闭环"]
        N1["多模态情境感知 (屏幕 + 摄像头 + 窗口轨迹)"] --> N2["三层视觉漏斗筛选 (元数据 / 4x4空间网格 / dHash去重)"]
        N2 --> N3["带短期情景时间线的 VLM 分析 (含可选 suggested_action)"]
        N4["Mem0 长期偏好与策略规则"] --> N5["自适应主动决策引擎 (专注度评分 + EMA反馈调优)"]
        N3 --> N5
        N5 -->|"一般陪伴"| N6["气泡评论 / 表情动作"]
        N5 -->|"高价值工作或报错"| N7["人机共驾提案卡片 (propose)"]
        N7 -->|"用户一键确认"| N8["DeepSeek Harness 执行 + approval-policy 安全审批"]
        N8 -->|"需远程确认时"| N9["Android 伴侣 iroh 加密审批与文件交付"]
        N6 --> N10["收集显式与隐式反馈 (采纳 / 忽略 / 别打扰)"]
        N7 --> N10
        N10 -->|"在线参数微调"| N5
    end
```

---

## 三、【增】核心创新点与高分增量设计

### 增 1：打通「情境感知 → 主动意图提案 → 人工确认 → Agent 执行」闭环（最高优先级）

这是将“桌宠聊天”与“桌面 Agent”真正融合为**「主动交互式桌面智能体」**的点睛之笔，且零安全退化。

#### 改造要点

1. **扩展结构化情境输出（[desktop_pet/perception/context_analyzer.py](../desktop_pet/perception/context_analyzer.py)）**
   - 在维持现有不执行代码、不操作电脑原则的前提下，允许 VLM 在 `kind ∈ {"error", "work"}` 时输出一个**纯文本建议草案字段 `suggested_action`**（默认 `null`），`parse_context` 严格校白名单与长度上限：

```json
{
  "kind": "error",
  "summary": "终端出现 Python ModuleNotFoundError 报错",
  "reply": "看到终端缺依赖报错了，要我让电脑 Agent 帮你排查环境并修复吗？",
  "emotion": "thinking",
  "importance": 0.85,
  "confidence": 0.92,
  "event_key": "python-missing-module",
  "express": true,
  "suggested_action": {
    "intent": "diagnose_error",
    "title": "排查并修复 Python 依赖缺失",
    "draft_prompt": "检查当前终端报错的缺失模块并定位虚拟环境配置问题，给出并验证最小修复方案。",
    "risk_hint": "可能读取项目依赖文件并请求执行环境检查命令"
  }
}
```

2. **新增第 5 种决策动作 `propose`（[desktop_pet/perception/proactive_agent.py](../desktop_pet/perception/proactive_agent.py)）**
   - 将 `Decision.action` 从 `Literal["quiet", "expression", "motion", "speak"]` 扩展为 `Literal["quiet", "expression", "motion", "speak", "propose"]`。
   - 仅当 `suggested_action` 合法、`kind ∈ {"error", "work"}`、置信度与重要度达标且满足可打扰门槛时，才返回 `propose`。

3. **人机共驾提案气泡与安全派发（[desktop_pet/bubble.py](../desktop_pet/bubble.py)、[desktop_pet/perception/controller.py](../desktop_pet/perception/controller.py)、[desktop_pet/agents/service.py](../desktop_pet/agents/service.py)）**
   - 气泡针对 `propose` 显示 3 个轻量按钮：`[交给 Agent 执行]`、`[仅解释原因]`、`[暂不需要]`。
   - **安全边界**：`suggested_action` 只是不可信参考草稿，**绝不自动启动 Agent**。只有用户显式点击 `[交给 Agent 执行]`，才通过 [application_controller.py](../desktop_pet/application_controller.py) 携带当前窗口元数据与摘要路由至 `ChatController` → `AgentService`（DeepSeek Harness），完整受控于现有三级权限和 [approval-policy.mjs](../agent_backend/deepseek_harness/approval-policy.mjs) 的 `tools/pre-execute` 审批闸门。

---

### 增 2：自适应主动交互决策引擎（纯自研核心算法升级）

用约 200～300 行纯 Python（零重外部依赖）将原本静态的阈值判断升级为具备“记忆、专注度意识和个性化学习”的自研算法模块，直接支撑课程论文的核心章节。

#### 1. 短期情景时间线（Episodic Context Buffer）
- 在 [desktop_pet/perception/controller.py](../desktop_pet/perception/controller.py) 内存中维护最近 5～8 条纯文本情境轨迹（`observed_at`、`process_name`、`kind`、`summary`、`dwell_seconds`，不保存图片）。
- 调用 `ContextAnalyzer` 时附加轻量轨迹摘要，使 VLM 能理解跨时间连续状态（如“同一个编译报错已停留 8 分钟”或“在论文 PDF 与代码编辑器间高频往返切换”）。

#### 2. 多信号专注度 / 可打扰度评估（Interruptibility Estimator）
- 不再仅看单一 `idle_seconds`，而是融合以下信号输出连续评分 `interruptibility_score`（范围 `0.0 ~ 1.0`）：
  - **窗口切换节奏**：过去 2 分钟的前台窗口切换次数与当前窗口连续停留时长；
  - **应用情境类别**：将 `process_name` 映射为 `coding`、`writing`、`reading`、`media`、`meeting_or_fullscreen`、`other`；
  - **双模态状态融合（屏幕 + 摄像头）**：当摄像头开启时，复用 [camera_controller.py](../desktop_pet/perception/camera_controller.py) 获取的低频在席/离席与状态线索（例如用户离席时抑制气泡，专注编码时提高门槛），将原来的简单互斥竞争变为协同融合。

#### 3. 用户反馈闭环与轻量在线自适应（EMA / Contextual Bandit）
- **采集隐式与显式反馈**：

| 用户行为 | 反馈类型 | 奖励信号 `r` |
| --- | --- | ---: |
| 点击 `[交给 Agent 执行]` 或点击气泡追问 | 强正向反馈 | `+1.0` |
| 气泡展示后自然停留消失（未交互也未关闭） | 弱负向（轻度忽略） | `-0.2` |
| 手动点击关闭气泡 / 选择 `[别再提醒]` | 强负向反馈 | `-1.0` |

- **持久化偏好状态**：按 `(app_category, event_kind)` 在 SQLite（[desktop_pet/conversations/store.py](../desktop_pet/conversations/store.py) 扩展 `interaction_preferences` 表）记录：
  - `ema_reward`（指数移动平均奖励）
  - `trial_count`（累计交互样本数）
  - `importance_offset`（动态重要度门槛偏移量）
  - `cooldown_multiplier`（冷却时间倍率，范围限定在 `0.7 ~ 3.0`）
- **可解释决策打分公式**：

$$
S_{\text{proactive}}(e, c) = w_1 \cdot \text{importance}(e) + w_2 \cdot \text{confidence}(e) + w_3 \cdot \text{interruptibility}(c) + w_4 \cdot \text{EMA\_reward}(\text{app\_cat}, \text{kind}) - \text{penalty}_{\text{cooldown}}
$$

当且仅当置信度满足硬底线（≥ 0.60）且 `S_proactive` 超过动态阈值时触发发言或提案；否则降级为仅表情 `expression` / 静默动作 `motion` 或 `quiet`。

---

### 增 3：情境感知与主动交互专项评测基准与消融实验方案

目前 [benchmarks/README.md](../benchmarks/README.md) 仅评估 Agent 任务执行，缺少**题目最核心的感知与主动决策评测**。建议新建 `benchmarks/perception_eval/`，用离线可复现的模拟桌面帧序列输出硬核对照数据。

#### 4 组必做对照实验设计

| 实验组 | 对照方案 | 核心评价指标 | 预期结论 |
| --- | --- | --- | --- |
| **Exp-1：VLM 调用成本消融** | A：定时无过滤全送 VLM<br>B：现行 64×36 MAD + SHA256<br>C：升级版三层漏斗（含 4×4 网格 + dHash） | VLM 请求次数、Token 估算消耗节省率、漏检率 | 方案 C 在视频播放/网页微滚场景下大幅削减冗余 API 调用 |
| **Exp-2：主动交互策略消融** | A：旧版静态阈值（`ProactiveAgent`）<br>B：专注度融合 + 在线反馈自适应 | 有效互动率（Precision）、误打扰率（False Alarm Rate）、F1 | 方案 B 在“高压编码 + 偶发报错”混合场景显著降低打扰 |
| **Exp-3：隐私安全守卫评测** | 构造含密码框、银行/验证码标题、黑屏、自窗口及遮挡窗口样本集 | 敏感画面拦截率、零图片落盘与零明文外发率 | 敏感拦截率 100%，自窗口与遮挡规则零误放 |
| **Exp-4：系统运行时开销剖析** | 汇总现有实测与压测脚本数据 | 空闲 CPU（已有基线单核 2.41% / 整机约 0.15%）、内存增量、感知-决策端到端 P50/P95 延迟 | 验证桌面陪伴轻量常驻、不抢占用户主任务资源 |

#### 推荐产出图表（直接用于报告与 PPT）
1. **API 请求量与 Token 节省率柱状图**（不同办公/娱乐场景下的三层过滤对比）；
2. **模拟连续工作流打扰收敛曲线**（展示随着用户负反馈累积，编码期间误打扰率如何逐轮下降）；
3. **端到端耗时分布拆解图**（本地采集 + 质量检测 + dHash 筛选 vs VLM 网络推理耗时占比）；
4. **隐私过滤边界混淆矩阵 / 拦截验证表**。

---

### 增 4：软件工程工程化加分项

1. **补齐自动化 CI/CD 流水线（拟新增 `.github/workflows/ci.yml`）**
   当前仓库尚未配置 GitHub Actions。新增多语言统一 CI 工作流可直接对应软工“工程规范与质量保障”得分项：
   - **Job 1 (`python-tests`)**：运行 `compileall` 语法校验、`pip check` 及桌面端核心 `unittest` 套件；
   - **Job 2 (`node-harness-tests`)**：在 `agent_backend/deepseek_harness` 运行 `npm test`（`test/*.test.mjs`）；
   - **Job 3 (`frontend-build`)**：在 `frontend/chat-ui` 运行 `npm ci` + `npm run build` + TypeScript 类型检查；
   - **Job 4 (`android-unit-tests`)**：在 `android/` 运行 Gradle JVM / Robolectric 单元测试与 Lint。

2. **增加「感知与决策透视台」（Explainable AI 演示面板）**
   将原有调试窗口重塑为面向答辩展示的可解释性仪表盘，实时呈现当前观测帧的：
   - 视觉差分分值与 4×4 空间活跃区域指示；
   - 隐私规则放行/拦截判定理由；
   - 当前专注度评分 `interruptibility_score` 与双模态状态；
   - `ProactiveAgent` 的实时打分拆解及动作决策结果（`quiet / expression / motion / speak / propose`）。

---

## 四、【改】架构提纯与叙事升级

### 改 1：升级本地视觉变化检测为「三层漏斗预筛选」（[change_detector.py](../desktop_pet/perception/change_detector.py)）

- **现存痛点**：
  1. 视频播放或局部小动图每 10 秒都会触发全局 MAD ≥ 0.08，导致频繁请求 VLM；
  2. 浏览器微滚 1 像素或状态栏时间变化 1 秒，即导致精确字节 SHA256 失效，使 [event_deduplicator.py](../desktop_pet/perception/event_deduplicator.py) 的画面指纹去重失效。
- **三层漏斗重构方案**：
  - **第 1 层（元数据语义门）**：判断 `process_name`、`window_title` 与窗口尺寸变化，结合时间间隔过滤纯抖动；
  - **第 2 层（4×4 空间网格变化分布）**：在既有 64×36 RGB 采样上划分 4×4 区块，区分“仅 1～2 块局部在动（如进度条/弹幕/时钟）”与“全局布局切换”，局部持续微动提高触发阈值；
  - **第 3 层（dHash / pHash 感知哈希去重）**：计算 64-bit 差异哈希（dHash），以汉明距离（如 `hamming_distance ≤ 5`）替代精确 SHA256 进行近似画面去重，解决微滚与小幅帧变化带来的重复计费。

### 改 2：让 Mem0 长期记忆反向驱动主动策略（[desktop_pet/memory/service.py](../desktop_pet/memory/service.py)）

- **现存痛点**：当前 Mem0 仅通过 `_CANDIDATE` 正则准入筛选后供普通聊天召回，与 `ProactiveAgent` 规则彼此孤立。
- **改造方案**：
  - 在 [desktop_pet/memory/policy.py](../desktop_pet/memory/policy.py) 与 `select_candidates` 中增加「交互策略偏好」识别（如用户输入 *“以后我写代码时除非报错，否则别打扰我”* 或 *“看 B 站视频时可以多聊聊”*）。
  - 将提炼出的策略偏好同步映射为结构化的场景先验权重（更新 `interaction_preferences` 或动态隐私关键词），打通 **自然语言对话 → 长期记忆 → 主动感知决策** 的个性化闭环。

### 改 3：统一并重构 `docs/` 文档体系，消除新旧口径冲突

- **已排查出的具体文档问题**：
  - [ON_DEMAND_AGENT.md](../docs/ON_DEMAND_AGENT.md) 上半部分已改为 DeepSeek Harness，但下半部分仍保留 1.0.2 及以前的 nanobot 41 项工具表与 UI-TARS 说明，容易让评审产生架构混乱的误解；
  - [PERCEPTION.md](../docs/PERCEPTION.md) 第 61～62 行默认参数表写为冷却 `30 秒` / 每小时 `30 次`，但第 130 行正文仍残留旧值 `180 秒` / 每小时 `6 次`；
  - `docs/` 根目录堆放 89 份文档，大量带日期的过程 QA 报告淹没了核心设计文档。
- **重构目标结构**：
  - `docs/01-requirements.md`：问题定义、目标用户场景、非功能性与隐私安全需求；
  - `docs/02-architecture.md`：总体分层架构图、感知-决策-提案-执行时序图、跨端 `aura-remote/1` 协议模型、SQLite/Qdrant 数据 ER 图、权限与隐私边界；
  - `docs/03-algorithms.md`：三层视觉预筛选、短期情景建模、专注度估计与在线自适应决策算法原理；
  - `docs/04-evaluation.md`：自动化测试矩阵、消融实验结果、性能基线与已知边界；
  - `docs/archive/`：统一迁入全部历史过程 QA 记录与旧版说明（如 `qa-*-202611*.md`、`R7_DELIVERY.md` 等）。

### 改 4：4 分钟一镜到底「端-边-云协同」答辩演示剧本

将散落各处的亮点串联成一条紧凑连贯的演示主线，避免答辩变成“功能报菜名”：

| 时间段 | 场景与交互动作 | 展示的核心技术点与创新闭环 |
| --- | --- | --- |
| `0:00 - 0:45` | **网页划词入聊 + 记忆固化** | 在浏览器中选中英文报错或论文段落，右键「问问鲸鱼娘」（`whale-ask` 扩展）提问，并在对话中设定个人工作偏好（写入 Mem0 + 本地 ONNX FastEmbed）。 |
| `0:45 - 1:45` | **视线跟随 + 隐私拦截演示** | 拖动桌宠并展示视线跟随（`eye_tracking.py`）与耳尾交互；切换到含“登录/密码”标题的窗口，在「透视台」展示**纯本地隐私拦截（不截图、零网络外发）**；随后切回视频页，展示三层漏斗节省冗余调用。 |
| `1:45 - 2:45` | **报错主动提案 + 人机共驾闭环** | 切到 IDE 运行出现真实报错，短期情景轨迹识别持续卡壳，`ProactiveAgent` 输出 `propose` 动作弹出提案卡片；用户点击`[交给 Agent 执行]`，启动 DeepSeek Harness 排查。 |
| `2:45 - 3:35` | **手机端 iroh 加密远程审批与接续** | 演示离开电脑后，Agent 尝试执行命令/改工作区外文件触发 `approval-policy.mjs` 询问，Android 伴侣通过 `iroh` QUIC 接收 `agent_interaction` 卡片并远程批准。 |
| `3:35 - 4:00` | **产物校验交付 + 反馈闭环** | Agent 完成任务后在手机端分块下载并校验 SHA256 查看修复报告；回到「透视台」展示本次正向采纳如何更新该场景的推荐权重。 |

---

## 五、【删 / 剥离】仓库瘦身与规避扣分清单

### 删 1：打 Tag 留档后彻底移除已废弃旧后端（强烈建议）

- **目标范围**：
  - `agent_backend/nanobot/`（109 个文件）
  - `agent_backend/ui_tars/`（35 个文件）
  - 对应已失效的一次性工具与测试脚本（如 `tools/audit_mxc_*`、`tools/qa_*_20261105.py` 等）。
- **操作规范**：先在仓库打保留历史快照的 Tag（例如 `git tag archive/legacy-nanobot-v1.0.2`），再从课程交付主分支干净移除这 144+ 个死文件，消除架构债与代码扫描扣分。

### 删 2：剥离或插件化重构 `desktop_pet/games/`

- **问题根源**：象棋/五子棋（10 个源文件 + 本地 Pikafish / Rapfi 引擎，仅 Pikafish 引擎与棋力文件即约 58 MB）虽能展示本地多模态对弈，但偏离“主动交互式桌面智能体”主命题，易被评委视为需求范围失控。
- **两种处理策略**：
  - **策略 A（省时减负版）**：从课程提交主分支移除或移至独立分支，答辩 PPT 不占核心篇幅；
  - **策略 B（架构加分版）**：在 `desktop_pet/` 抽象一个轻量的 `PetExtension` / 插件注册协议，将棋类重命名打包为独立可选示例插件（默认不随核心加载）。反过来把“功能杂多”转化为**“微内核 + 可扩展插件架构”**的软件工程设计亮点。

### 删 3：将 1,259 个美术中间过程文件移出 Git 主仓

- **目标范围**：`美术资产/`（1,259 个 Photoshop 源工程、测试预览和诊断记录图片）及 `deliverables/` 下的冗余重复交付物。
- **建议做法**：迁移至独立的资源归档仓库或 GitHub Release 资产包；主仓库仅保留运行时实际加载的 `assets/` 及必要的打包说明文档，显著提升仓库克隆与代码审查体验。

### 删 4：收敛重复 UI 入口

- **目标范围**：合并与现代化同窗设置页（[settings_page.py](../desktop_pet/ui/settings_page.py)）功能重叠的旧版调试选项卡（[debug_panel.py](../desktop_pet/ui/debug_panel.py)）。
- **收敛规则**：日常用户配置统一收口到聊天窗内同窗设置页；`--debug-panel` 保留但精简为专注于算法观测与答辩演示的**「感知与决策透视台」**。

---

## 六、分阶段落地路线图与软工评分映射

### 6.1 时间受限版（1～2 周冲刺：性价比最高路径）

- [ ] **P0（删 1 + 删 3）**：打 Git Tag 后删除 `nanobot/`、`ui_tars/` 死代码与 `美术资产/` 过程稿，让代码结构瞬间清爽。
- [ ] **P0（增 1）**：实现 `ContextAnalyzer.suggested_action` + `ProactiveAgent` 的 `propose` 动作 + 气泡确认后路由至 `AgentService` 的完整闭环与单元测试。
- [ ] **P1（增 3 + 改 3）**：补齐 `benchmarks/perception_eval/` 至少 2 组量化对比实验（成本节省 + 隐私拦截）；统一 `docs/` 四件套并归档历史 QA 文档，修正参数不一致描述。
- [ ] **P1（增 4）**：新增 `.github/workflows/ci.yml`，确保自动化测试绿灯徽章可用。

### 6.2 完整高分版（3～4 周冲刺：冲击优秀标杆）

- [ ] 完成 **时间受限版** 全部任务；
- [ ] **P1（改 1）**：在 `ChangeDetector` 落地 4×4 空间网格 + dHash 感知哈希三层漏斗；
- [ ] **P1（增 2 + 改 2）**：实现短期情景时间线、双模态专注度融合评估、`interaction_preferences` SQLite 反馈调优表及 Mem0 策略偏好回流；
- [ ] **P2（增 4 + 删 2 + 删 4）**：将 `--debug-panel` 改造为「感知与决策透视台」；视时间将 `games/` 剥离或重构为插件接口；
- [ ] **P2（改 4）**：按 4 分钟一镜到底脚本录制备用演示视频并完成现场答辩彩排。

### 6.3 改造项与软件工程评审维度映射表

| 软工评分维度 | 对应核心改造项 | 答辩时可呈现的硬核证据 |
| --- | --- | --- |
| **系统创新性** | 增 1（主动提案共驾闭环）、增 2（情景时间线 + 自适应决策）、改 2（记忆驱动策略） | 从“被动问答/孤立气泡”进化为“懂情境、可记忆、敢提案、受审批约束”的桌面智能体 |
| **架构设计质量** | 删 1（清除 144 死文件）、删 2（微内核/去耦合）、改 3（架构图/时序图/ER 图规范化） | 清晰的分层依赖边界、统一权限审批流、无冗余历史债务 |
| **算法与量化验证** | 改 1（三层视觉漏斗）、增 3（4 组消融实验 + 图表） | 可复现的 VLM 成本节省率、误打扰下降曲线、隐私零泄露与开销实测数据 |
| **工程规范与工具链** | 增 4（GitHub Actions CI）、删 3（仓库资产治理）、删 4（UI 收敛） | 多语言自动化流水线、干净的 Git 目录结构、全套标准软工文档 |
| **答辩演示感染力** | 增 4（决策透视台）、改 4（4 分钟跨端闭环剧本） | 桌面 + 浏览器 + 手机端无缝协同的一镜到底业务流展示 |
