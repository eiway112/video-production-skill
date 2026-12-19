# AI视频制作工作流 - 智能体协作规范

> 本文件是发布仓根目录探测标记之一（`AGENTS.md` + `程序文件/` 同时存在），**文件名不可更改**。
> 非同构目录部署时，可改用环境变量 `VIDEO_WORKFLOW_ROOT` 显式指定根目录。

---

## 核心原则（Tier 1）

### 1. 单一权威源原则

**规范**：任何信息不得同时存在于多个地方。

| 信息类型 | 权威源 | 消费者 |
|---------|-------|--------|
| 场景定义 | `narration.json` | 编译器 → `_compiled_scenes.json` |
| 事实与出处（项目级） | `facts.json`（台账）＋各来源快照字节 | `content_facts_gate` → 预检 check 13c ｜`pipeline_runner._step_inputs` 预检步登记 |
| 时间轴 | HTML `T-block` | GSAP代码 + `adjust_timeline.py` |
| 字幕 | `.srt` 文件 | 字幕后处理 + 交付验收 |
| 交付路径 | `config/delivery` | 交付脚本 + 完工报告 |

**实施**：
- 所有消费者通过 `_gsap_time_utils.py` 读取 T-block/S-block
- 配置不再 hardcode 场景，只声明 `narration_source` 指针
- 禁止"为方便"维护本地副本

### 2. 输入指纹与自动失效

**规范**：输入变化 → 指纹变化 → 相关步骤自动失效，强制重新执行

**机制**：
- 每个步骤记录输入的 SHA256 哈希（配置、旁白、HTML）
- 修改任一输入 → 步骤及其下游自动标记为 `invalidated`
- `should_rerun_step()` 检查指纹是否一致
- 缓存命中 ⇔ 输入未变 AND 步骤已通过

**代码位置**：`pipeline_state_fingerprint.py`

### 3. 产物真实性门禁

**规范**：所有"成功"都必须通过真实数据验证，禁止虚报

**三层门禁**：

| 层级 | 检查项 | 触发时机 |
|-----|--------|---------|
| TTS | 音频文件存在、非零、能解析、非静音 | step1_generate_tts() 末尾 |
| 媒体 | 视频/音频流、时长一致、字幕不溢出 | postprocess 前 |
| 报告 | 无硬编码 PASS，所有状态源自真实测量 | 交付阶段 |

**视觉边界采样**：`visual_boundary_check.py` 在每场景时长的 30%/50%/70% 三点采样，取最坏值（content_bottom 最大者）判定场景 PASS/FAIL；比旧两点采样更严，旧项目边缘内容可能由 PASS 变 FAIL，属预期质量增强。

**代码位置**：`verify_tts_product.py` + `media_qa_gate.py` + `generate_completion_report.py`

**内容溯源与画面绑定**：项目声明 `facts.json` 或 config 顶层 `content_facts` 后，预检 check 13c 核来源快照 SHA256、引文逐字命中、来源等级、旁白数字出处与状态说明；判据唯一住 `config/quality/content_facts_rules.json`。表格／对比行／参数 HUD 的值来自某条事实时，在该事实的可选 `visual_bindings` 中声明场景与行，预检按 HTML DOM 对撞 `key` 与 `contains`；未声明不硬判，声明后 HTML 取不回则判 UNTESTED。**边界**：台账只证记账与已声明绑定合规，不证内容为真，也不证“这一行语义上就该放这个值”；填写方式住 `AI视频制作工作流模板/分镜设计模板_AI导演模式.md`「画面绑定 `visual_bindings`」节。

### 4. 完整依赖链强制

**规范**：HARD_GATES 定义了不可跳过的依赖关系

**关键约束**：
```
preflight → tts → timeline → render
                ↓          ↓
              verify      visual_check
                ↓          ↓
              postprocess → delivery
                ↓
          completion_report
```

**禁止**：
- render 不能跳过 tts（确保有音频）
- postprocess 不能跳过 visual_check（确保画面合规）
- 交付不能跳过 final_media_qa（确保质量）
- `--quick-fix` 会将渲染链前置步骤标记为 `skipped`，delivery 硬门禁据此必然拦截（`error_code=QUICKFIX_BLOCKED`）——quick-fix 仅用于快速排查，不产生可交付产物

### 5. 仓库定位与发布纪律

**规范**：本仓是**发布仓**，唯一开发源为「视频制作工作流」仓。
- 本仓代码文件禁止直接编辑，仅接受从开发仓导出覆盖
- 文档类热修可例外，但修改后必须回灌开发仓
- 发布固定走「开发仓开发 → 导出 → 验证 → push」流程

**紧急热修例外**：满足以下全部条件时，允许直接修改本仓并事后回灌开发仓：
1. 影响范围已确认为 P0（阻断渲染/交付）
2. 修改范围不超过单文件 10 行
3. 修改后 24 小时内完成开发仓回灌并通过回归测试

---

## 操作规范（Tier 2）

### 场景数据模型

**必须字段**（所有场景）：
- `scene_id`：唯一标识（s0, s1, s2...）
- `type`：cover | content | transition
- `start`, `end`, `duration`：秒数
- `narration`：旁白文本（cover/transition 可为空）
- `narration_required`：布尔值

**可选字段**：
- `subtitle_required`: 是否需要字幕
- `assets`: 引用的图片文件
- `audio_file`: 对应的 TTS 音频文件

### HTML 场景结构契约

所有场景 div 必须声明：
```html
<div data-scene-id="s1" 
     data-scene-entry="gsap|static" 
     data-scene-subtitle-safe="true|false">
     <!-- 内容 -->
</div>
```

编译器自动输出这些属性，手写 HTML 需手动添加。

### 数值规范

**旁白与字幕中的数值**：一律使用阿拉伯数字
- ✅ 正确："30小时"、"5%"、"20元"
- ❌ 错误："三十小时"、"百分之五"

**例外**：仅保留成语（三心二意）与序数（第三），由 `narration_digits_rules.json` 管理

### 破坏性操作审核

**要求**：批量删除/覆盖前必须：
1. 列出所有涉及文件的路径
2. 确认无已交付内容被覆盖
3. Git 记录清晰

**工具**：`project_cleanup.py --execute` 提供事务式清理

### 观感与听感类改动的三条纪律（Tier 2，2026-11-05）

1. **量级哨兵先于出件**：任何"给人看／听"的对照件，交付前须用手上同口径的参照读数比一次命中频率或量级，相差 >3 倍即判**取数面失效**、禁止出件。
2. **不在已验收材料上做修补**：改进只落在新项目的上游（写稿形态、引擎与节奏参数、画面动效），不在末端做波形／画面手术——修补失败时损失是"把能交付的改成不能交付"，收益只是"也许更好"。
3. **因果未确认不得升格为机制**：测量到某量与参考片有差，不等于该量决定感知；新机制须先有一条**由人的一手判断确认的因果**，再谈落地。

### 渲染纪律与错误恢复

**预览驱动迭代**：修订任务修改 HTML 后，必须先跑 `instant_preview.py`（秒级出图）确认画面生效且无溢出，确认后才进入渲染；**禁止把全量渲染当预览用**。场景级增量渲染由 render 步**自动尝试**（基线齐备即触发，不再需要开关）：仅场景 div 内容变化时走 PATCH，样式/脚本/时间轴/旁白有变则降级全量；显式退出用 `--no-scene-patch`（旧 `--scene-patch` 已降为兼容 no-op）。

**修订轮改动落点**：改表格值、补一列、调几何时优先写在场内元素的内联 `style`，不动 `<style>` 类规则与场景外结构；后者会改变 `outside_scene_hash` 使增量渲染回退 FULL。判据与合法例外住 `AI视频制作工作流模板/新路径实施_踩坑清单与防范检查表.md` A5 样例注释，此处不复述。

**容器裁切自查**：preview 步在 `instant_preview` 成功后另跑 `scene_overflow_probe.py`，量 `overflow:hidden/clip` 祖先对内容的裁切像素；读数落 `temp/_scene_overflow_check.json` 并留痕 `state.scene_overflow_check`。`[SCENE-OVERLAP-WARN]` 只告警不阻断，但新写 HTML 出现裁切须改布局，不得忽略。

**观感类修订的取数顺序（2026-11-08 立；2026-11-11 补预览填充率；2026-11-22 补信息层覆盖、编排四榜与遮挡点名）**：节奏/动效类修订按 静态面（`choreography_profile.py`，零渲染，出**推进覆盖率**与**信息层覆盖**两榜＋各自的"最低三场/最长无变化段"，外加 cue 节拍中位与最大；同面的预检 7j 判"抬起态元素提前在场"与"覆盖盒左右同为负外扩"，WARN 不阻断）→ 预览（字幕安全区／文字塌陷／柱溢出／`[LAYOUT-FULLNESS]` 主体区填充率／`[CHOREO-PREVIEW]` 四榜带秒位／`Box Overlap` 绘制盒压他人字形点名——**这些榜全部只点名、不进退出码**，对照它改版面而不是等交付后投诉）→ **渲染产物**（`--step render` 只出 `temp/render_raw.mp4`，不落交付槽位、不进入交付态）→ 对 `render_raw.mp4` 跑 `generate_completion_report.py --project-name X --video-file <render_raw.mp4>` 读 `frame_occupancy`（在动占比与静止窗清单）决定是否继续 → 再走完整链。**三把尺方向互斥，不得用任一数字单独下结论**：推进覆盖率量"时间轴声明了什么"，像素在动占比量"产出里动了多少"（可被亚像素位移与常驻光斑循环刷分），信息层覆盖只统计归属为信息层的元素且是**下界**（辅助函数内按数据挂载的动效静态面归因不到）。**不要把 `--resume` 当"只跑到渲染看看"**：链跑到 postprocess 就会落交付槽位并进入交付态，那个中间构建即是一次交付。反过来说，观感迭代轮次一开头就按最终交付名命名。

**错误恢复纪律**：
1. 步骤失败后**先定点诊断，禁止直接 `--fresh`** 全量重置——优先 `--resume`（自动回退到最早失效步）或 `--quick-fix`；长视频（≥300s）或有渲染产物时，`--fresh` 必须显式追加 `--confirm-fresh` 并确认破坏清单
2. 每个子步骤的完整输出落盘至 `过程产物/日志/{config}_{step}_*.log`，失败时 `pipeline_state.json` 记录 `log_path`，完工报告 issues 同步引用
3. 全量渲染前自动备份基线（`render_raw.prev.mp4`），已交付成片在覆盖前自动备份并受交付态拦截保护；覆盖已交付成片须改用 `_修订NN` 后缀
4. **长任务后台执行**：pipeline／render／postprocess 等超过前台命令时限的任务，一律用工具的后台执行入口并等待系统完成通知；禁止用相同参数轮询日志大小或进程状态。需要中途进度时看任务监控或使用一次持续事件监听，不得以重复 Bash 调用替代等待。

**转场（场景切换）不得依赖交叉淡化**（2026-11-06 实测）：场景根是透明底（内容层之下有常驻不透明底衬）时，淡入淡出只能让两场内容以半透明状态压在同一位置——**α 之和恰为 1 也不等于看不见下层**。写法取**边界瞬间硬切**（`tl.set`），画面变化交给元素入场承担；封面退场可保留极短淡出以维持封面契约。自查用 `transition_overlap_census.py`（叠印峰值／双可见秒，描述面、不裁定）。

**本纪律当前无机算兜底**（不得读成"门禁会拦住交叉淡化"）：预检 7g `check_transition_occlusion` 判据对象是场景根 `fromTo` 的**遮挡与不可见**（立即渲染盖场／揭示只活在转场窗），不裁 opacity 交叉淡化；`transition_overlap_census.py` 只给读数、不进 issues 也不进退出码。可抄写法与例外口径见 `AI视频制作工作流模板/HyperFrames_HTML模板参考基准.md` §3.3 及 `templates_06_复用组件库.md`「转场组件」表。

---

## 工作流路由（Tier 3）

### 入口选择

| 输入类型 | 工具链 | 优先级 |
|---------|-------|--------|
| AI 导演模式（推荐） | 素材盘点 → 分镜 → HTML → 渲染 | ⭐⭐⭐ |
| HyperFrames HTML | HyperFrames → 渲染 | ⭐⭐ |
| PPT/Word | Doc2Markdown → HyperFrames → 渲染 | ⭐⭐ |
| Markdown 脚本 | OpenMontage → 渲染 | ⭐ |
| 网页 URL | 抓取 HTML → HyperFrames 渲染 | ⭐ |

### 执行模式与四轴验收

- **任务单元**：一个用户授权目标只验收一次；代码提交、文档回填、Release 附件不各自重启 L3。最终交付物与最终代码差异构成唯一验收面。
- **快速路径**：缺省 `production`。内容、HTML、素材变更且不改共享 Harness 时，只跑 pipeline 的 `completion_report` 六维技术审计，不触发独立 Critic/Evaluator 或安全 L3。已授权、预算受限、内容非敏感、可重试且不自动发布的计费 TTS 不单独定 L3，仍核授权、预算、幂等与成本记录。
- **工程路径**：修改共享脚本或配置才用 `engineering`；本仓 engineering 仍按既有契约提供 Critic/Evaluator 双证据。父协议不再因受控计费 TTS 自动升 L3；共享验收判据、治理机制或跨项目安全边界变更仍强制三角色，其他 L3 按父协议选择复核方式。外部协议强制 L3 时，严格验收只在最终交付物和最终代码差异上跑一次。`acceptance_mode` 由配置或 `--acceptance-mode` 声明；验收强度 L0–L3、预检 `gate_mode` 均不是执行模式。
- **冻结点**：共享代码审核在渲染前完成；渲染后冻结共享代码和配置，只有阻断交付的缺陷才修，并集中一次重渲。Evaluator 终审只对冻结候选出具，候选物哈希或 commit 变化即重审。
- **机器链**：pipeline 只负责 `preflight → tts → timeline → preview → render → verify → visual_check → postprocess → delivery → completion_report`。Critic/Evaluator、项目域体检、治理台账、provenance 与版本追溯是主智能体过程，不伪装成 pipeline step。
- **状态与证据**：`delivery_acceptance.py` 是四轴投影唯一裁定源，输出 `temp/acceptance_status.json`。视频交付、技术验证、治理验收、业务验收分别裁定；技术 FAIL 阻断交付，治理 FAIL 不改写交付事实，业务验收只认用户明确证据。工程模式须提供项目域体检、独立复核、治理检查三件证据，并由 `evidence_binding` 绑定成片、完工报告和治理证据集合；缺证或身份失配不得判 PASS。production 不读取、不哈希治理三件套。
- **复用**：同一成片、同一报告、同一治理证据只投影复用，不重生成报告、不重复审计；任一输入变化即不可复用并点名变化来源。绑定只回答能否复用，不替代各轴有效性裁定；工程失配后先重审，再显式接受新基线，失败投影不得推进旧基线。治理/业务证据变化不使技术完工报告失效；缓存命中仍按当前模式重投影。验收专属字段不进入技术指纹，旧项目未声明这些字段时保持原输入表示。

### 参照文档

- **技术基准**：`AI视频制作工作流模板/HyperFrames_HTML模板参考基准.md`
- **设计输出**：`AI视频制作工作流模板/分镜设计模板_AI导演模式.md`
- **踩坑清单**：`AI视频制作工作流模板/新路径实施_踩坑清单与防范检查表.md`

---

## 音画同步约束（Tier 3）

**原则**：场景窗口由 TTS 时长驱动，禁止手工塞入 dead-air

**实施**：
- `pipeline_runner.py` 默认对 `adjust_timeline.py` 传入 `--shrink`
- 自动收敛 window > TTS+margin 的场景
- 任一场景 dead-air 超过阈值（默认 3.0s）→ 拒收

**句内标点停顿（强制面）**：逗号／顿号／冒号在波形层补齐到 `audio_sync_rules.json → intra_pause_enforce.min_seconds`（默认 0.25s，低于句间的 0.4s 以保持停顿层级）；只在两侧字符都是**实测时刻**时动刀，插值时刻拒动刀并点名（由裁定侧按未测归因，不是漏治）。缺省开。要更长／位置更明确的停顿用 `narration.json` 场景字段 `pause_marks`（`after` 锚词＋`ms`）声明，**不要靠改写旁白文本去凑**。

**阈值表**：`config/quality/audio_sync_rules.json`

**shrink margin 唯一权威值**：`audio_sync_rules.json` 的 1.5s，任何脚本不得另设分叉默认值

---

## TTS 引擎纪律（Tier 3，2026-08-06；2026-11-07 增 ElevenLabs；2026-11-10 切主引擎）

**原则**：全仓统一 **ElevenLabs 为主引擎**（2026-11-10 用户裁定，缺省值住 `_script_env.DEFAULT_TTS_ENGINE`）；Qwen（DashScope CosyVoice）与 Edge-TTS 仅限存量项目按 config 显式声明保留，新项目禁止声明 `tts_engine: "qwen"` / `"edge"`。禁止跨引擎自动降级（音色不一致）——失败即报错，修复后重跑。

**为什么改主引擎（2026-11-10 实测留痕）**：此前缺省虽已切 elevenlabs，但**项目 config 全部显式声明 qwen**、`scene_config_generator.py` 与 `scene_compiler.py` 两处生成路径又各自写死 `qwen`/`longanling_v3`，三道口子叠在一起 → 真实项目 100% 走 Qwen，ElevenLabs 从未实跑过一次（历史日志 `TTS engine: elevenlabs` 命中 0）。改主引擎必须同时改三处：①存量 config 的显式声明；②两条 config 生成路径的引擎缺省与缺省音色；③本节与 README 的口径。**只改缺省值是无效动作**——显式声明永远覆盖缺省。

**elevenlabs（2026-11-07 接入，2026-11-10 转为主引擎）**：需 `ELEVENLABS_API_KEY`（落 `程序文件/配置/openmontage.env.local`，该文件已 gitignore）；`voice` 传 voice_id，缺省 Arthur（`xQsp9uyB3OResmXFYuFx`，技术讲解主音色），Gavin（`YGeNjTKY1wBaKygyl4y8`）为案例/叙事备选。模型缺省 `eleven_v4`（单请求上限 10000 字符，超限报错不分片）。四条边界：①**不支持 SSML `<break>`**——项目若声明 `pause_marks`，`pause_marks.plan_scene` 按既有语义直接抛 `PausePlanError`，不静默忽略（波形层的句间 0.4s / 句内 0.25s 强制与引擎无关，照常生效）；②术语误读修在**送引擎的文本**上，唯一权威源 `config/quality/tts_pronunciation.json`（只收真人听感确认过的词条，修法优先"只改切分不换字形"的零宽分隔），旁白原文/字幕/ASR 对齐/词级 cue 全部沿用原文；③该表、模型、`eleven_voice_settings` 与术语表字节指纹**都进 TTS 缓存键**，换任一项即重合成；④**非音频响应不得当音频落盘**（2026-11-17）：区域封锁返回的不是音频而是 `HTTP 200 + text/html` 错误页（实测约 1.6 KB），旧守卫只有一条尺寸地板（`len(data) < 500`），于是错误页被写进 `scene_N_<hash>.mp3` 并计入 `done: X/Y scene(s) ok`——假绿要到下游 ffmpeg 才炸，且报错（Invalid data found when processing input）不指向网络层。现落盘前三腿并联：尺寸地板（旧判据逐字保留，未放宽）＋ Content-Type 须 `audio/*` ＋ MP3 魔数（`ID3` 头或帧同步头，不轻信服务端自报）；"跟随 302 后拿到 HTML" 与 "服务端直接回 200+HTML" 两种形态必须可区分，故取数面同轮读出响应字节、Content-Type 与**最终 URL** 三样。任一不符即抛错：不写入缓存位、不计入 ok 计数、已有缓存位不被半截覆盖。自证出口（只读）：`GET /v1/user` 须回 `200 application/json`，回 302 到 `geo-restriction` 即为区域封锁。Windows 侧真实成因＝注册表中的代理条目是裸 `host:port` 形态，CPython `getproxies_registry` 会丢弃它，须显式设 `HTTPS_PROXY`/`HTTP_PROXY`。未知引擎名一律抛错——`generate_tts` 不再"不是 qwen 就落到 edge"。**pause_marks 的处置（2026-11-07 用户裁定）**：带停顿声明的项目切 elevenlabs 时**删掉该项目的 `pause_marks`**（弃声明、接受引擎自身韵律），不另建"文本切分＋补静音"机制——那会与现有声明面并存成两套真相，且破坏整段韵律。**语速参数**：ElevenLabs 不读 Edge 语速语法，`rate`/`pitch` 声明了不生效（加载时告警）；调语速用 `eleven_voice_settings.speed`（标度 1.0 为原速，`+5%` ≈ `1.05`）。config 里不要写 `rate`/`pitch`——那会每次加载都告警且让人误以为语速已生效。

**qwen 存量保留面**：存量项目可继续声明 `tts_engine: "qwen"`，音色 `longanling_v3` + `cosyvoice-v3-flash`（2026-08-06 从 cosyvoice-v2/longanling 升级，v3 韵律更自然；旧注释"v3 需专属域名"实测不成立）。模型-音色严格配对（官方约束）：未显式声明 `qwen_model` 时由 `_infer_qwen_model` 按音色推断；存量 v2 音色（如 `longanling`）自动匹配 `cosyvoice-v2`，既有项目零变化。情感控制：仅 Instruct 音色有效（`longanyang`/`longanhuan`），通过 config `tts_instruction`（或 `audio.instruction`）声明，格式严格遵循官方（如"你现在说话的角色是一个旁白，你说话的情感是neutral。"）；非 Instruct 音色声明指令会告警。

**全引擎共通**：
- 断句/句间停顿：TTS 内部韵律不可控，已由 `_enforce_sentence_pauses` 波形层强制（最小停顿 0.4s，见 `config/quality/audio_sync_rules.json` sentence_pause）
- rate/pitch 沿用 Edge 语法声明（如 `+5%`/`+0Hz`），qwen/edge 分支消费；elevenlabs 分支不消费（见上）
- 引擎进 TTS 缓存键（`_tts_cache_key`）：换引擎即换键，旧音频不会被当作新引擎的产物复用（部分重渲会造成场次间音色不一致）

---

## 交付约束（Tier 3）

### 素材文件治理

**统一存放规则**：所有 AI 生成素材（ImageGen、渲染截图等）统一存放至 `素材文件/图片/`，**禁止**出现在项目根目录。

**ImageGen 输出处理**：
- 图像生成工具若默认输出到根目录 `vibe_images/`，生成后必须立即将图片移动至 `素材文件/图片/` 并删除 `vibe_images/` 空目录
- `.gitignore` 已兜底忽略 `vibe_images/`，但物理文件仍需清理
- 项目根目录不允许出现任何非规划目录（参见项目结构）

### 成果文件治理

**位置**：
- 视频 → `成果文件/视频/{项目名}.mp4`
- 字幕 → `成果文件/字幕/{项目名}.srt`

**命名**：
- ✅ 中文业务名：`{业务描述性名称}.mp4`
- ✅ 修订后缀：`{项目名}_修订01.mp4`
- ❌ 技术词：清单不在此处手抄——交付裁定面唯一权威源 `config/quality/delivery_gate_rules.json → audit.prohibited_terms`（由 `generate_completion_report` 消费）；本仓不承载工作区卫生扫描面，其超集判据住开发仓侧，故此处只留指针

**约定**：
- 已交付文件不得覆盖（需修订时加后缀）
- 交付后用 `project_cleanup.py --execute` 清理中间产物
- 永不手工触碰成果文件

### 完工报告

**生成工具**：`generate_completion_report.py`

**数据来源**：
1. ffprobe 输出（视频元数据）
2. pipeline_state.json（流水线执行状态）
3. SRT 解析（字幕统计）
4. 文件系统（文件大小、修改时间）

**结构化错误码**：`pipeline_state.json` 中失败步骤记录含 `error_code` 字段，取值 `GATE_BLOCKED` / `SUBPROCESS_FAILED` / `OUTPUT_MISSING` / `VERIFY_FAILED` / `QUICKFIX_BLOCKED` / `UNKNOWN`（未指定时归 `UNKNOWN`）；外部工具判定交付状态时应将 `QUICKFIX_BLOCKED` 视为禁止对外发布。

**自适应门禁**：成片时间戳一致性校验的容差随时长缩放——`min(120s, 10s + 5% × 视频时长)`，参数集中在 `config/quality/delivery_gate_rules.json`，防止长视频被固定容差误杀。

**禁止**：任何硬编码的 "COMPLETED"、"PASS" 或 "成功"

---

## 环境与工具版本

**最小依赖**：
- Python >= 3.10
- FFmpeg >= 4.4（含 silencedetect）
- Node.js >= 18 LTS（HyperFrames）
- Git 2.0+

**安装**：
```bash
pip install -r 程序文件/requirements.txt
```

详细依赖与快速开始见 `README.md`。
