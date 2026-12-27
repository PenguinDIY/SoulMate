# SoulMate

SoulMate 是一个**本地优先的模块化灵魂伴侣**。它不实现唤醒、语音识别、大模型对话或语音合成，而是通过 HTTP 把五个独立的 PenguinDIY 项目——KWS、ASR、Animus、CosyVoice、Avatar——接成一条完整链路，并以浏览器面板提供适配器热切换、模块健康检查、唤醒词词表、固定条件语句播报和运行记录；虚拟形象由 Avatar 自己的网页或桌面悬浮窗独立展示，不内嵌在 SoulMate 面板中。它适合在本机把“唤醒 → 识别 → 带人格与记忆的回复 → 语音回答”的闭环跑起来，并可按需由独立的 Avatar 页面做虚拟形象演绎，同时保留每个环节独立启动、替换和排查的自由。

## 一眼看懂

- 面板与 API：`http://127.0.0.1:50050`，用 `python -m soulmate` 启动
- 五个角色：唤醒 `wake` → 转写 `asr` → 对话 `llm` → 合成 `tts` → 形象 `avatar`（可选，在网页或桌面展示）
- 五个默认端口：KWS `50020`、ASR `50010`、Animus `50040`、CosyVoice `50000`、Avatar `50030`
- 五个服务是独立项目，不在本仓库内；SoulMate 不加载它们的模型
- 虚拟形象：Avatar 是一个浏览器 Live2D 内核；启用后由 SoulMate 驱动探出头/进入、语音、表情与动作、告别/离场，渲染页在 Avatar 自己的网页或桌面悬浮窗中显示（不在 SoulMate 面板内嵌）
- 本地数据默认写入 `./data`；`data/config.json` 保存模块配置、唤醒词词表、条件语句和密钥

## 语音链路

```text
麦克风 → KWS（50020：唤醒词、声纹校验、录音）
       → ASR（50010：录音转写）
       → [剥离开头唤醒词]
       → Animus（50040：对话、人格、长期记忆，SSE）
       → [清理 Markdown/表情（可选）]
       → CosyVoice（50000：已保存音色流式 PCM / WAV 合成）
       → 回复文本 + 音频（默认由主机系统扬声器播放；启用 Avatar 且独立渲染页就绪时，也由虚拟形象播放并表演）
```

KWS 监听器会自动拿到通过校验的录音；面板也可以上传音频或直接输入文本。音频入口从 ASR 开始，文本入口直接从 Animus 开始，两者随后都进入 CosyVoice。五个服务各用独立进程；SoulMate 负责路由、阶段编排、配置和记录，服务故障会被归属到具体阶段。同一时刻只有一轮运行经过 ASR → Animus → CosyVoice，由运行锁串行化（见 [docs/architecture.md](docs/architecture.md)）。Avatar 不在语音链路的关键路径上：它离线或 Avatar 独立渲染页没打开时，回复语音仍按主机/浏览器方式播放。

默认由**运行 SoulMate 的主机系统扬声器**播放。在「语音输出」启用“表演时间线”后，支持时间线的 Animus 在生成回复时按语意和动作变化安排台词；SoulMate 收到完整计划后逐段合成，首段完成立即播放，在播放期间预合成下一段。无需等待全部音频。Avatar 离线时仍可按计划合成。没有时间线时使用下文的兼容路径。

## 模块与适配器

每个角色都有可切换的适配器；默认对接 PenguinDIY 本地服务，另一种是对接 OpenAI 协议兼容的服务。

| 角色 | 默认 kind / 服务 | 默认地址 | 其他 kind | 说明 |
| --- | --- | --- | --- | --- |
| `wake` | `kws`（KWS） | `http://127.0.0.1:50020` | `manual` | KWS 唤醒、声纹、录音；`manual` 只用面板输入，不监听 |
| `asr` | `asr`（ASR） | `http://127.0.0.1:50010` | `openai_asr` | 本地 ASR 用 `/v1/audio/transcriptions`；OpenAI 类型基地址需含 `/v1` |
| `llm` | `animus`（Animus） | `http://127.0.0.1:50040` | `openai_llm` | Animus 支持 SSE、人格与长期记忆；OpenAI 类型用 `/chat/completions` |
| `tts` | `cosyvoice`（CosyVoice） | `http://127.0.0.1:50000` | `openai_tts` | CosyVoice 需要已保存音色；OpenAI 类型用 `/audio/speech` |
| `avatar` | `avatar`（Avatar） | `http://127.0.0.1:50030` | — | 浏览器 Live2D 虚拟形象：启动探出/进入、退出告别/离场、语音/表情/动作控制 |

在面板保存模块设置后，SoulMate 在进程内重建适配器并重启 KWS 监听器，不需要重启 SoulMate 进程。`avatar` 只有 `avatar` 一种 kind。

## 仓库结构

```text
SoulMate/
├─ soulmate/
│  ├─ __main__.py      # CLI：python -m soulmate
│  ├─ app.py           # FastAPI 路由、鉴权中间件、静态面板
│  ├─ config.py        # 配置规范化、校验、脱敏、原子写入
│  ├─ pipeline.py      # 适配器生命周期、运行队列、KWS 监听器、持久化
│  ├─ launcher.py      # 本地模块启动命令、项目路径/绑定地址与独立进程拉起
│  ├─ audio.py         # 唤醒词剥离、TTS 文本清理、音频扩展名/时长
│  ├─ adapters/        # base.py + wake.py/asr.py/llm.py/tts.py/avatar.py + __init__.py 注册表
│  └─ web/             # 原生 HTML/CSS/JS 面板与 logo.svg
├─ tests/              # pytest
├─ scripts/            # 启动辅助脚本
├─ docs/architecture.md
├─ requirements.txt / pyproject.toml / .env.example / LICENSE
```

## 安装与启动

准备 Python 3.10+；五个服务各自可用的环境（KWS、ASR、CosyVoice 为 Python，Animus 与 Avatar 为 Node.js）；以及支持麦克风和 `fetch` 的现代浏览器。SoulMate 本身不需要 GPU，GPU 由下游服务使用。不要将下游服务的依赖装进 SoulMate 的虚拟环境。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # Linux/macOS：source .venv/bin/activate
python -m pip install -r requirements.txt
```

`requirements.txt` 包含 `fastapi`、`uvicorn`、`httpx`、`python-multipart`、`python-dotenv` 和 `pytest`。

先按各项目自己的说明启动五个独立服务，并在另一个终端保持运行，确认健康检查：

| 服务 | 端口 | 健康地址 |
| --- | --- | --- |
| KWS | `50020` | `http://127.0.0.1:50020/health` |
| ASR | `50010` | `http://127.0.0.1:50010/health` |
| Animus | `50040` | `http://127.0.0.1:50040/api/health` |
| CosyVoice | `50000` | `http://127.0.0.1:50000/api/health` |
| Avatar | `50030` | `http://127.0.0.1:50030/api/health` |

如果只用语音链路而不需要虚拟形象，可以把 `avatar` 模块停用；它未启用或渲染页未打开时不影响其它模块。若服务在别的端口，启动后在面板“模块管理”里改对应的 `base_url` 即可；Animus 的测试实例也可能在 `17788` 等端口，不需要改 SoulMate 代码。然后在仓库根目录启动：

```powershell
python -m soulmate
```

打开 `http://127.0.0.1:50050`。参数：`--host`（默认 `.env` 的 `127.0.0.1`）、`--port`（默认 `50050`）、`--open`（自动打开面板；Avatar 模块已启用时按偏好打开 Avatar 显示端）、`--version`。看到 `SoulMate 0.1.0 -> http://127.0.0.1:50050` 即启动成功。

也可以使用辅助脚本（脚本会自动使用 `.venv`，找不到时回退到系统 `python`）：

**Windows 双击启动**：双击仓库根目录的 [`start.bat`](start.bat)。它会启动 SoulMate、自动打开面板（Avatar 模块已启用时按偏好打开 Avatar 显示端），并在启动失败时停住窗口显示错误，不会一闪而过。在终端里也可以带参数运行它：

```powershell
.\start.bat --port 8788          # 带参数时不自动开浏览器
.\start.bat --port 8788 --open
```

PowerShell / Linux 脚本：

```powershell
.\scripts\start.ps1                 # 使用默认 127.0.0.1:50050
.\scripts\start.ps1 -Port 8788 -Open
```

如果系统执行策略禁止运行本地脚本，可用：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start.ps1 -Port 8788
```

```bash
./scripts/start.sh                  # Linux/macOS；首次使用前可执行 chmod +x scripts/start.sh
./scripts/start.sh --port 8788 --open
```

即使下游服务还没启动，SoulMate 面板也能打开；总览会显示模块离线，语音链路要等对应服务就绪后才能跑通。

## `.env` 配置

`python -m soulmate` 会自动加载 `.env`。先复制样例（PowerShell：`Copy-Item .env.example .env`；shell：`cp .env.example .env`）。

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `SOULMATE_HOST` | `127.0.0.1` | 默认监听地址；`--host` 优先 |
| `SOULMATE_PORT` | `50050` | 默认监听端口；`--port` 优先 |
| `SOULMATE_DATA_DIR` | `./data` | 配置、运行记录和音频根目录；相对路径按进程启动目录解析 |
| `SOULMATE_ACCESS_TOKEN` | 空 | 设置后启用 API 访问令牌；修改后需重启 |
| `SOULMATE_KWS_URL` | `http://127.0.0.1:50020` | 首次生成配置时的 KWS 地址 |
| `SOULMATE_ASR_URL` | `http://127.0.0.1:50010` | 首次生成配置时的 ASR 地址 |
| `SOULMATE_LLM_URL` | `http://127.0.0.1:50040` | 首次生成配置时的 Animus 地址 |
| `SOULMATE_TTS_URL` | `http://127.0.0.1:50000` | 首次生成配置时的 CosyVoice 地址 |
| `SOULMATE_AVATAR_URL` | `http://127.0.0.1:50030` | 首次生成配置时的 Avatar 地址 |

**五个 URL 只用于首次创建配置**。如果 `data/config.json` 已存在，后来改 `.env` 的 URL 不会覆盖它；请在面板改地址，或备份/移除配置文件后重新生成。

## 面板导览

- **总览**：五个模块的在线/离线/加载中/已停用状态、KWS 监听器状态、运行数量汇总与最近运行；顶部状态持续轮询。启用 Avatar 且其服务在线时，虚拟形象在 Avatar 网页或桌面悬浮窗显示，SoulMate 面板不内嵌它；用 `--open`（`start.bat` 默认）启动时，会在打开面板的同时按偏好打开显示端。侧栏“退出服务”可在确认后关闭 SoulMate 进程（按语音输出偏好处理退出语句）。
- **语音实验**：麦克风录音、上传音频、输入文字；回复音频默认由主机系统扬声器播放（优先按表演时间线逐段合成，首段完成即播放），「语音输出 → 面板自动播放（备用）」开关只控制系统播放失败或 `tts_playback=browser` 时的浏览器回退播放。运行中显示各阶段和流式回复，最近一次结果保留在页面上。
- **语音输出**：集中设置默认音色与语速、动态音色与语速、播放方式、PCM 流式播放、时间线与预合成、朗读文本清理、Avatar 口型和动作。顶部显示设置对应的优先输出路径，点击“保存语音输出”生效。“面板自动播放（备用）”仅保存在当前浏览器，适用于语音实验页的对话和各页面的条件播报。选择“仅合成，手动回放”时，两类音频均保存到运行记录，不自动出声或驱动形象。
- **模块管理**：分页配置五个角色的适配器类型、启用状态、地址、API Key 和选项；可测试健康、查看/修改远端状态，并调整管线参数。SoulMate 启动时会自动检测并拉起未运行的本地模块（可通过 `pipeline.auto_launch_modules` 关闭）。侧边栏提供**显存搬运**切换开关，可直接把 CosyVoice 合成模型在显存和内存之间搬运；CosyVoice 页的远端卡片显示对应状态。唤醒页还提供独立的**唤醒词词表**编辑器，并可把词表同步到本地 KWS 项目（写入 `config/keywords_raw.txt`、运行 `scripts/build-keywords.ps1`，并**完整重启 KWS 服务进程**让新关键词生效）。Avatar 页的远端卡片显示模型、展示相位/可见性、客户端与就绪数，并提供“探出头 · 进入”“发送动作”和“退场”按钮；动作列表来自 Avatar 项目的 `avatar.config.json`，虚拟形象本身显示在独立网页或桌面悬浮窗中，本面板不做内嵌。还可以记录本地项目路径、绑定 IP/端口和可选运行时，并直接拉起对应的独立模块进程；页面顶部提供“一键启动”和“一键关闭”来批量处理五个本地模块。保存后立即热切换。
- **条件语句**：为启动、退出、释放显存和加载显存设置固定播报。随机选句后直接进入语音输出，不经过 Animus；开启时间线时可用换行指定分段。
- **API 管理**：在本机开启或关闭[对外汇报](#对外汇报-api)、复制或重置专用密钥，按音频、文本、表演查看调用次数和最近运行。默认关闭。
- **运行记录**：查看每次运行的来源、状态、输入、转写、流式与最终回复、各阶段耗时和错误；可播放输出音频、回看输入音频。若启用了令牌，可通过侧栏“访问令牌”重新输入（保存在浏览器 `localStorage`）。

## 配置详解

### KWS（唤醒）

适配器选项：`poll_interval`（默认 `1.2` 秒，`0.5`–`10.0`）、`strip_wake_word`（默认开启）。唤醒词词表已从适配器选项中独立为配置顶层的 `wake_words`（每行一个或数组，默认含“你好小智”，不能包含 `@`、`#`、`:` 或换行）。

**唤醒词词表与 KWS**：`wake_words` 只决定 SoulMate 在转写开头剥掉哪些词，**不会自动改变 KWS 实际激活的关键词**。KWS 读取的是自身项目里的 `config/keywords.txt`（由 `config/keywords_raw.txt` 经 `scripts/build-keywords.ps1` 生成）。要让 KWS 按 SoulMate 的词表激活，在“模块管理 → 唤醒”中编辑词表并点击“同步并重启 KWS”：SoulMate 需要已填写 KWS 本地项目路径，会写入 `keywords_raw.txt` 的 `词语 @标签` 行、运行生成脚本，然后**结束当前 KWS 服务进程并用项目启动脚本重新拉起**，等待 `/health` 就绪后返回；生成失败会恢复原有两个关键词文件。KWS 未运行或重启失败时，文件仍会写入，接口会返回重启失败提示，稍后可在 KWS 侧重启。

> **为什么“重启内核”没用**：KWS 的 `/api/kernel/restart` 只是停止/启动工作线程，`_ensure_models()` 会复用已经加载的 `WakeWordDetector`，而关键词文件只在检测器创建时读取一次，因此内核重启不会重载新的 `keywords.txt`，`/api/state` 里的 `wake_words` 也仍来自服务启动时读取的旧配置。必须重启整个 KWS 服务进程（或修改 KWS 内核代码让重启时重建检测器）。SoulMate 的“同步并重启 KWS”已经按完整服务重启处理。

旧配置里 `wake.options.wake_words` 会在加载或保存时迁移到顶层 `wake_words`。

“模块管理 → 唤醒”的远端卡片可读写 KWS 的 `speaker_threshold`（**命令段**声纹余弦阈值，KWS 默认 `0.45`）、`wake_threshold`（**唤醒段**声纹余弦阈值，KWS 默认 `0.40`）以及 `auto_transcribe`（KWS 保存录音后是否自行转写）。远端更新只接受这三个字段，其它键返回 400；唤醒词关键词命中阈值（KWS 的 `kws.keywords_threshold`，默认 `0.25`）属于 KWS 自己的设置，不是声纹阈值，也不在 SoulMate 的远端字段中，请在 KWS WebUI 调整。SoulMate 管线始终会对收到的录音执行自己的 ASR 阶段，`auto_transcribe` 只影响 KWS 侧行为。

声纹需要先在 KWS 中注册说话人（enrollment）并保留至少一个 profile。若 KWS 开启 `require_enrollment` 或 `verify_wake_word`，没有可用声纹时录音可能不会通过校验，SoulMate 也不会收到可处理的 `recording_saved` 事件。

**唤醒词剥离**（`soulmate/audio.py` 的 `strip_wake_prefix`）：只在转写**开头**匹配，不删句中出现的词；比较时忽略空白和 Unicode 标点，所以唤醒词内部的标点/空格、以及开头的标点均可容忍，例如 `你好，小智！今天……` 会剥成 `今天……`；大小写不敏感，唤醒词按长度从长到短匹配，成功后移除前缀及其后紧跟的空白/标点。它不做同音字纠正或模糊匹配（如 ASR 把“小智”写成“小志”通常不匹配），请同时核对 KWS 的唤醒词和 SoulMate 的 `wake_words`。

### ASR（语音识别）

选项：`model`（传给 ASR，默认 `sensevoice`）、`language`（`auto`/`zh`/`en`/`yue`/`ja`/`ko`，`auto` 不发送语言字段）、`response_format`（`verbose_json` 默认，或 `json`）、`timeout_seconds`（默认 `120` 秒，`10`–`600`）。本地 `asr` 请求 `POST /v1/audio/transcriptions`；`openai_asr` 的基地址须包含 `/v1`，请求 `POST /audio/transcriptions`。健康检查分别使用 `/health` 和 `/models`；模型加载期间模块可能返回 `loading`，此时尚未就绪。

本地 ASR 的「推理后端」仅用于本地启动，保存后重启 ASR 生效，默认 `funasr`。在 ASR 仓库中用其 Python 环境执行 `python scripts/export_onnx.py` 后可选 `onnx_cpu`、`onnx_cuda`、`onnx_int8`。CUDA 和 INT8 选项分别要求匹配的显卡环境和量化模型。ONNX 走轻量能量分段，时间边界、富文本和识别结果可能不同，尤其是量化版本；选择后请核对远端卡片中的实际后端和回退原因。未安装 ONNX 也可继续用原后端。

### Animus（对话）

选项：`session_mode`（`latest` 默认，先读 Animus 会话列表并把最新一条的 `sessionId` 随消息发送以延续上下文；`new` 每轮不携带会话 ID）、`timeout_seconds`（默认 `180` 秒，`10`–`900`）。远端卡片读取 `/api/providers`（provider、默认 provider/model、推理档位、协议）、`/api/personas` 与 `/api/persona`（人格预设、当前人格及内容）、`/api/sessions`（最近会话，最多展示 20 条）。可执行“切换人格”“设为默认模型”“重置最新会话”。厂商的 API Key、base URL 等由上游 Animus 维护，SoulMate 不保存；每次运行的 `session_id` 会记入结果。聊天走 `POST /api/chat`（SSE），解析 `meta`、`delta`、`reasoning`、`done`、`error`、`state`、`memory` 等事件。

### CosyVoice（语音合成）

先在 **CosyVoice Studio 或旧版 WebUI 保存至少一个音色**；SoulMate 不提供创建音色的接口。

1. 在「模块管理 → 合成」保存 CosyVoice 仓库根目录和本机 HTTP 地址（默认 `http://127.0.0.1:50000`，可改端口，须与启动端口一致）。启动合成服务，等待 Runtime 就绪。只有旧项目缺少 `local/start-runtime.ps1` 时才回退 Full；已在运行的 Full 可直接点「打开 WebUI」。
2. 从本机回环地址进入面板，点「打开 Studio」。首次打开会从同一项目执行 `local/start-studio.ps1 -Port 50060 -RuntimeUrl http://127.0.0.1:50000 -IdleSeconds 600`，面板在新标签页等待就绪。已启动时复用；闲置 10 分钟自动关闭默认开启，取消勾选后下次启动传 `0`，不会立即改变运行中的进程。Studio 不参与五模块自动启动、一键启停或退出策略，关闭它不影响合成。
3. 保存音色后回到卡片，点「刷新音色」和对应的「试听」，仅在当前浏览器播放，不修改默认音色。要长期使用该音色，前往「语音输出」保存。
4. 关闭时 Studio 忙会返回 409，稍后再试。若端口已被其他服务占用、项目不匹配或无法确认监听进程，面板不会强制结束进程。检查已保存路径、`50060` 和 `data/logs/studio.log`；Windows 需能读取监听进程命令行，其他平台需 `lsof`、`ps`。

选项：`voice`（已保存音色名；留空则自动使用 `/api/voices` 返回的第一个音色，没有保存音色时 TTS 阶段失败并提示先保存）、`speed`（默认 `1.0`，`0.5`–`2.0`）、`timeout_seconds`（默认 `180` 秒，`10`–`900`）。健康检查/音色列表使用 `/api/health`、`/api/voices`。

- **边生成边说**：在「语音输出」选择系统播放并打开此项，保存后生效。仅适用于 Animus 对话，默认关闭。收到正文完整句子即可合成和播放，尾句等最终回复，最多 32 段。前面的话一旦播放就无法撤回；若服务改写了已提交的前缀，本轮停止，不重播。此模式不请求表演时间线、额外动作或动态音色/语速，仍可按句同步 Avatar 口型。条件语句不受影响。
- **表演时间线**：关闭「边生成边说」并保持 `tts_timeline=true` 可保留 Animus 的语义分段、动作和语音参数。收到最终 `done` 即可开始处理，不必等记忆总结。同步 Avatar 时每段发送一份完整 WAV，系统播放时形象静音；浏览器模式由就绪的 Avatar 播放，否则由面板播放合并录音。
- **流式 + 系统播放**：打开 `tts_streaming`，没有同步 Avatar 且有效语速为 1× 时，CosyVoice 可流式合成整句或对话首段。PCM 启播缓冲初始 120 ms，按历史供音间隔在 100–600 ms 之间调整；不足阈值的短句在流结束时立即提交。首段音频收齐后可在播放期间预合成下一段 WAV。最终仍保存整轮录音。运行记录中的 `tts_first_pcm_ms` 和 `tts_first_write_ms` 分别表示从发起流式合成到收到音频、首次提交播放器的时间，不含 LLM 耗时，也不是实测声卡出声时间。
- **兼容模式**：同时关闭边生成边说、时间线和 PCM 流式播放后整段合成。Animus 未返回有效时间线时，保留旧版 `speech`/`actions` 或普通正文，不按字数硬切；没有就绪的 Avatar 时可回退流式 PCM。仅不支持 Avatar 控制的其他 LLM 在 Avatar 同步且时间线开启时沿用标点分句。
- 每段合成失败时原地重试一次，再失败则标记 TTS 阶段失败并报告段号，不从头重播。PCM 在首次提交播放器前失败可回退完整合成；提交后再断流则停止，避免从头重复播放。

若管线的 `clean_tts_text` 开启，合成前会移除代码块、HTML、URL、Markdown 图片/链接语法、强调符号和 emoji；原始回复仍原样写入运行记录。

带显存换出管理的 CosyVoice（`penguindiy/local` 分支）会在 SoulMate 侧边栏显示一个**显存搬运**切换开关：当前在显存时点击会释放到内存，当前在内存时点击会加载回显存；开关文字会显示当前状态（显存/内存、合成中、游戏保护中、加载中/释放中等），加载或释放过程中、游戏全屏保护期间会自动禁用。通过 `POST /api/modules/tts/actions`（`{"action": "offload" | "load"}`）转发到 CosyVoice 的 `POST /api/offload` / `POST /api/load`；`GET /api/modules/tts/remote` 的 `offload` 字段与 `/api/health` 的状态一致，并在「模块管理 → 合成」的远端卡片显示当前显存状态、空闲时间/换出阈值、活动请求数、PyTorch 显存占用等信息。CosyVoice 的空闲自动换出默认关闭（可在其启动参数中启用），游戏全屏时仍会暂停加载；退出游戏后开关会恢复可用。旧版 CosyVoice 没有这些接口或当前不是 CosyVoice 适配器时，开关会保持禁用并显示原因，不影响语音合成。

### Avatar（虚拟形象）

Avatar 是一个独立的 Node.js 项目（[PenguinDIY/Avatar](https://github.com/PenguinDIY/Avatar)），默认地址 `http://127.0.0.1:50030`。它提供浏览器 Live2D 渲染页和 HTTP + SSE 控制内核；SoulMate 里只有 `avatar` / `avatar` 这一种 kind，也可以把整个模块停用而不影响语音链路。适配器选项只有 `timeout_seconds`（默认 `30` 秒，`1`–`120`），用于等待浏览器确认 `enter`/`leave` 指令。

- **切换显示模式**：进入「模块管理 → Avatar → 形象显示模式」，点击 **Web 网页**（默认）或 **桌面悬浮窗**，再点已选模式可重新打开。使用已保存的服务地址和启用状态，不会提交表单草稿。在线切换成功后保存 `modules.avatar.display_mode`；离线或停用只保存偏好。播报中冲突、桌面未就绪等失败会显示原因，保留原偏好。上方徽章表示实际显示端，勾选表示偏好。
- **桌面准备**：使用新版 Avatar、本机回环地址（例如 `http://127.0.0.1:50030`）和 Node.js 22.12+，在 **Avatar 仓库**依次执行 `pnpm install`、`pnpm desktop:install`。仍按原方式启动 Node 服务，由 Avatar 启停 Electron。切到桌面时网页形象隐藏，切回 Web 时复用已就绪网页；无就绪页时才在运行 SoulMate 的主机上请求浏览器打开。旧版及远程服务可继续用 Web。
- **启动规则**：`--open`、模块启动、重启、一键启动成功后，已启用的 Avatar 按保存模式打开。无 `--open` 时启动 SoulMate 仍可自动拉起 Node 服务，但不会主动打开显示端。没有就绪端时语音按原策略回退。显示模式不改变语音输出偏好。
- **启动条件语句**：配置欢迎语并启用 Avatar 口型同步与动作时，`--open` 启动的桌面或 Web 形象先在屏幕外加载待命。首段合成后下发 `enter`，入场完成再 `speak`；已在场时不重复入场。没有欢迎语时照常显示，合成最终失败时解除待命。系统模式下 Avatar 静音，浏览器模式由 Avatar 发声。
- **退出条件语句**：同样开启同步与动作时，最后一段通过 `leave` 告别离场。关闭动作则只用 `speak` 同步口型，关闭同步或使用手动模式则不发送形象指令。
- **对话驱动的表演**：`POST /api/chat` 携带 `avatar.timeline: true`、可用 `actions` 和 `voices`。Animus 校验后返回 `done.avatar.segments`，每段必须有 `text`，可选 `voice`、`speed`（0.5–2.0）和 `actions`（每段最多 4 个，限已声明的表情和动作）。整轮 1–32 段。例如：

  ```json
  {"segments":[
    {"text":"你回来啦！今天累不累？","actions":[{"type":"motion","name":"wave"}]},
    {"text":"坐一会儿吧，我陪你。","speed":0.95,"actions":[{"type":"expression","name":"smile"}]}
  ]}
  ```

  每段 `speak` 只携带本段台词、动作与 WAV。表演语速由 TTS 适配器实际支持情况决定。
- **运行记录**：`avatar.segments` 包含台词、动作及合并音频内的 `start_ms`、`duration_ms`。展开“表演时间线”点击台词可从该处回放音频，不会再次驱动形象。`tts_segments` 为合成段数，`tts_segment_retries` 记录重试的段号（从 1 开始）。
- **面板远端操作**：Avatar 页显示模型、展示相位/可见性、客户端与就绪数、动作列表，并提供“探出头 · 进入”“发送动作”“退场”按钮；对应 `GET /api/modules/avatar/remote` 和 `POST /api/modules/avatar/actions`（`enter`/`leave`/`stop`/`action`，`action` 需带 `name`）。
- **本地启动**：与 Animus 相同，执行 `node src/server.js`，用环境变量 `AVATAR_HOST` / `AVATAR_PORT` 设置绑定地址；`runtime_path` 可指定 Node.js 路径。`avatar` 页的 `launch` 配置在“模块管理 → 本地启动”里填写。
- **注意**：它下线、被停用或独立渲染页没有打开时，语音链路不受影响，只是没有虚拟形象展示。Avatar 的构建产物 `dist/` 已随其仓库提交，`node src/server.js` 可直接启动；若修改了 Avatar 前端源码，需要先在 Avatar 仓库执行 `pnpm build`。接口、模型和动作配置见 [Avatar README](https://github.com/PenguinDIY/Avatar#readme)。

### 管线参数

| 参数 | 默认 | 范围 | 作用 |
| --- | --- | --- | --- |
| `retain_runs` | `100` | 1–1000 | 最多保留的运行数；超出后从最旧已完成/失败运行起删除，并清理对应音频 |
| `clean_tts_text` | `true` | 布尔 | 合成前清理 Markdown、HTML、URL 和 emoji |
| `max_audio_mb` | `30` | 1–200 | 单次上传或 KWS 录音大小上限 |
| `max_text_chars` | `8000` | 100–20000 | 文本输入字符上限 |
| `tts_live` | `false` | 布尔 | Animus + 系统播放时，按增量正文提前开口，覆盖对话时间线 |
| `tts_timeline` | `true` | 布尔 | 向 Animus 请求语义时间线；条件语句按换行分段 |
| `tts_prefetch` | `true` | 布尔 | 播放当前段时提前合成下一段，关闭则等待上一段播放完成 |
| `tts_streaming` | `true` | 布尔 | 系统播放且未同步 Avatar 时，普通语速的单句或对话首段优先 PCM |
| `tts_dynamic_voice` / `tts_dynamic_speed` | `true` | 布尔 | 允许 Animus 指定音色 / 语速；关闭后使用语音输出中设置的默认值 |
| `tts_avatar` / `tts_actions` | `true` | 布尔 | 发送对话音频和台词给 Avatar / 允许额外的表情与动作 |
| `tts_playback` | `system` | `system` / `browser` / `manual` | 系统扬声器 / 浏览器（优先 Avatar 显示页）/ 仅生成音频供手动回放 |
| `auto_launch_modules` | `true` | 布尔 | SoulMate 启动时自动检测并拉起已启用但未监听的本地模块（只处理配置了本机地址和项目路径的模块） |

音色和语速仍保存在 `modules.tts.options.voice` 和 `modules.tts.options.speed`，不再在模块管理的 JSON 中重复编辑。旧配置或请求若只提供 `tts_streaming` 而没有 `tts_timeline`，两项沿用同一个值；要分别控制，请同时传入两项。

### 条件语句（服务与显存搬运播报）

“条件语句”只决定何时触发、说什么。固定台词按原文使用默认音色和语速，不调用 ASR 或大模型，不产生动态音色、语速或动作指令。所有事件均遵循「语音输出」中的播放方式和 Avatar 偏好。

| 条件 | 触发时机 |
| --- | --- |
| 启动服务（`service_start`） | 在后台等待 CosyVoice 健康检查通过后播报，最长等待 120 秒；等待期间不阻塞面板或其他语音任务，退出时不再补播欢迎语 |
| 退出服务（`service_stop`） | 在关闭连接前输出；需要面板接收时等待确认，手动回放模式保存录音后退出 |
| 释放显存（`tts_offload`） | 通过侧边栏开关或 `POST /api/modules/tts/actions` 把 CosyVoice 从显存换出到内存并实际发生搬运时 |
| 加载显存（`tts_load`） | 通过同一个入口把 CosyVoice 从内存搬回显存并实际发生搬运时 |

显存搬运播报的合成顺序经过特别处理：**释放显存**的语句会在换出前先用仍在显存里的模型合成好，等换出动作完成后直接播放 WAV；否则播报请求 `/api/tts` 又会把刚换出的模型加载回显存。**加载显存**的语句在换入完成后合成播放。`POST /api/modules/tts/actions` 返回 `changed: false`（例如模型已经在目标状态）时不会重复播报。CosyVoice 自身后台的空闲自动换出（若已启用）、全屏游戏保护换出不触发这里的条件（它们无法在换出后合成语句而不重新加载模型）；这类自动换出不会覆盖/删除你配置的手动搬运语句。

每个条件下可以独立新增或删除多条启用语句，触发时随机选一条；保存时整表替换并立即生效（不需要重启）。页面按条件分组显示，每组内部的“新增语句”“删除”只影响该条件。所有条目保存在 `data/config.json` 的 `event_phrases` 中，字段为 `event`、`text`（最多 500 字符）和 `enabled`；旧配置中其它已移除条件的条目会在加载时自动丢弃。

启用表演时间线后，同一语句中每个非空行是一段（最多 32 段，超出部分并入最后一段），不按标点或字数强拆；可提前合成下一段。单段在系统播放、没有同步形象且支持流式输出时可走 PCM。释放显存是例外：先预合成全部 WAV，再执行换出。

系统播放失败或浏览器模式下没有就绪的 Avatar 时，由面板顶部的“条件播报”条接收。启用“面板自动播放（备用）”才自动播放，否则点击“播放”。手动回放模式始终静音，可在运行记录找到“条件播报”录音，包括上次退出的告别语。主动点击“试听”只在当前浏览器播放，不触发系统事件或形象动作。

## 本地模块启动

模块管理除了配置 HTTP 适配器，还可以记录每个本地模块项目的路径，并从面板直接拉起它们的独立进程（只有以下本地 kind 可用）。

| 角色 / kind | 项目路径应为 | 使用的启动方式 |
| --- | --- | --- |
| `wake` / `kws` | KWS 仓库根目录 | `scripts/start-kws.ps1 -HostAddress <ip> -Port <port> -NoBrowser` |
| `asr` / `asr` | ASR 仓库根目录 | `scripts/start-asr.ps1 -HostAddress <ip> -Port <port>` |
| `llm` / `animus` | Animus 仓库根目录 | `node src/server.js`，通过 `ANIMUS_HOST` / `ANIMUS_PORT` 设置绑定地址 |
| `tts` / `cosyvoice` | CosyVoice 仓库根目录 | `local/start-runtime.ps1 -Port <port>`；旧项目回退 `local/start-webui.ps1` |
| `avatar` / `avatar` | Avatar 仓库根目录（包含 `src/server.js`） | `node src/server.js`，通过 `AVATAR_HOST` / `AVATAR_PORT` 设置绑定地址 |

每个模块的 `launch` 配置包含：

- `project_path`：项目仓库根目录（应包含上表所列启动脚本 / 入口文件）；
- `host` / `port`：启动时绑定的 IP 和端口，默认从 `base_url` 推导；在面板里修改这两个值会自动同步 Base URL；
- `runtime_path`：可选，指定运行时。Animus 与 Avatar 需要 Node.js，如果系统 `PATH` 中没有 `node`，填入 `node.exe` 的完整路径；KWS / ASR / CosyVoice 的启动脚本会自行寻找 Python，通常留空。

**启动时自动拉起**：默认 `pipeline.auto_launch_modules=true`。SoulMate 优先调度 CosyVoice、ASR，五个模块并行探测和拉起，接口仍按原有角色顺序返回。总览卡片优先显示服务自身上报的初始化耗时（悬停可看分项）；未上报时显示本次启动到首次检测就绪的耗时，包含轮询误差。进程已启动但健康检查尚未通过不算就绪。

1. 跳过未启用、当前 kind 不支持本地启动、启动地址不是本机、或没有填写项目路径/项目目录不存在的模块；
2. 对配置了本机地址和端口的模块做 TCP 探测，端口已在监听时视为已运行，不会重复拉起；
3. 未监听的模块调用与“启动本地模块”相同的独立进程启动方式，结果记录到 `/api/status` 的 `auto_launch` 字段和启动日志。

`auto_launch_modules` 可在面板「模块管理 → 管线偏好」关闭。自动拉起和手动“一键启动”都不会接管或停止已运行的模块进程。

**退出与常驻**：在「模块管理 → 管线偏好」设置 `pipeline.residency`。`keep`（默认）保留服务；`stop` 只关闭本次由主控创建且启动进程仍存活的服务树，不根据端口回收外部服务；`eco` 停止本次启动的 KWS 和 Avatar，保留 Animus，换出本机可搬运的语音模型；`custom` 按 `exit_actions` 为每个角色设置 `keep` / `stop`，ASR 和 TTS 还可选择 `offload`。仅正常退出时执行，手工关闭模块不受影响。节能策略也会作用于已复用的本机模型；若下次自动拉起时发现服务仍在监听，会按原策略尝试后台回载。模型推理忙时跳过，不强行中断。

**显存联动**：`POST /api/voice/memory` 接收 `{"action":"offload"}` 或 `{"action":"load"}`，面板也提供对应按钮。按 ASR、TTS 顺序执行且不触发播报；不支持的服务和固定 CPU 后端跳过。`pipeline.asr_game_guard` 默认关闭，开启后主控每 3 秒读取本机 CosyVoice 的游戏保护状态，联动暂停原本在显卡上的 ASR 并在游戏结束后恢复。ASR 暂停时转写返回 503。主控异常退出后若仍暂停，可在识别卡片手动加载。ONNX Runtime 显存不能由 PyTorch 统计。

在“模块管理 → 本地服务管理”点击“启动”时，面板会先保存当前模块配置，然后以**独立进程**拉起该项目；启动输出写入 `data/logs/<role>.log`。启动后用“测试连接”或模块状态查看服务是否就绪，必要时直接查看日志文件。顶部“一键启动”会优先调度合成、ASR，并行启动五个可本地启动的项目，跳过 `openai_*` / `manual` 等不支持本地的适配器，并用顶部显示约 3 秒的消息汇总每个模块的结果；“一键关闭”会按模块配置的端口和对应的命令行特征（如 `kws.server`、`app.server`、`src/server.js`、`local/runtime.py` 或 `webui.py`）查找本地进程并结束，同时清理残留的重复实例。停止只匹配本地主机、Python/Node 进程、端口/项目路径特征，不会在端口配置错误时贸然结束其它服务；远程主机上的模块不支持从这里关闭。默认保留模块进程；选择退出策略后仅在正常退出时执行，配置热切换或保存不会自动停止已运行的模块。KWS / ASR / CosyVoice 的启动方式依赖 PowerShell，Animus 与 Avatar 依赖 Node.js；`openai_*` 适配器没有本地项目，不能从这里启动。“关闭”和“重启”只操作当前模块，使用已保存的配置，不会保存页面上的草稿。重启前先校验项目和运行时；模块未运行时直接启动，停止失败或端口仍占用时中止。更换端口前应先关闭旧进程，再保存新端口并启动。新版 CosyVoice Runtime 只监听 `127.0.0.1`，Full 启动脚本仍监听 `0.0.0.0`。

侧栏“退出服务”会先弹出确认框，然后调用 `POST /api/shutdown`；通过 `python -m soulmate` 启动时，面板请求会在约 0.3 秒后让 Uvicorn 退出，并在关闭客户端连接前播放“退出服务”条件语句。若使用其他 ASGI 宿主且未接入关闭回调，接口返回 400 并提示当前启动方式不支持从面板退出。

## KWS 监听器与游标

1. 仅当 `wake` 启用且适配器为 `kws`（`supports_watch`）时启动监听任务；`manual` 永不轮询。
2. 启动时先取一次基线（读取 KWS 最新事件 ID），只处理比它更新的事件。**重启 SoulMate 或保存配置后不会补播启动前积压的旧录音**。
3. 每轮用 `after=<cursor>&limit=200` 拉取事件，只处理 `type == "recording_saved"`、未被拒绝且带录音 ID 的事件，下载音频后交给管线；`triggered` 计数记录触发次数。
4. 游标推进到本批最后一个事件 ID（无事件时用 `last_id`）；若 KWS 事件日志重置导致 `last_id < cursor`，则改为从 `0` 重新拉取。游标只存在于监听任务内存，不写入配置或数据库；监听器出错时等待后重试。
5. 单条录音下载失败会记入 `last_error` 并继续处理其它事件，这一轮游标仍会推进，因此不会自动重试失败的旧录音。切换适配器、保存配置或停止服务会重建监听任务并从新基线开始，期间的录音也不会被补处理。

`/api/status` 的 `watcher` 给出 `state`（`disabled`/`starting`/`watching`/`error`/`stopped`）、`cursor`、最后轮询/事件时间、最近错误和触发次数。

## 数据保存在哪里

默认 `./data`（可用 `SOULMATE_DATA_DIR` 改变）：

```text
data/
├─ config.json                    # 完整配置（含 API Key，注意保护）
├─ runs/<run-id>.json             # 阶段、文本、模型、用量、错误
├─ audio/<run-id>.input.<ext>     # 上传或 KWS 的输入音频
├─ audio/<run-id>.output.wav      # 合成回复
├─ audio/announce-<id>.wav        # 条件语句播报（运行时临时文件，启动时清理）
├─ logs/<role>.log                 # 本地模块独立进程的启动日志
└─ config.broken-<时间戳>.json     # 配置损坏时的自动备份（如发生）
```

`data/` 被 `.gitignore` 忽略。`config.json` 的 API Key 明文保存（写入后尝试设为仅当前用户可读），公共 API 只返回脱敏预览；运行记录中的内部文件名会在公开 API 中去掉，改用 `/api/runs/{id}/input` 与 `/api/runs/{id}/audio` 提供音频。服务重启时，仍为 `queued`/`running` 的运行会标记为失败；完成/失败运行按 `retain_runs` 清理，正在执行的不会被清理。

## 对外汇报 API

从运行 SoulMate 的设备打开 `http://127.0.0.1:50050` → **API 管理** → **外部调用**。首次开启时复制专用密钥，离开页面后只显示预览。开关立即生效并跨重启保存；关闭会拒绝新提交、查询和音频下载，不中断已受理的任务。重新开启沿用原密钥，重置则立即作废原密钥，且新密钥无法读取此前的结果。密钥丢失请重置。

所有外部请求都使用 `Authorization: Bearer <密钥>`，无需提供面板令牌。下面的 Python 示例使用已安装的 `httpx`；先把密钥放入调用方环境变量 `SOULMATE_REPORT_KEY`。三个调用**按需选一个**，每次 POST 都会触发一轮真实运行。

```python
import os, time
import httpx

headers = {"Authorization": "Bearer " + os.environ["SOULMATE_REPORT_KEY"]}
base = "/api/reports/v1"
with httpx.Client(base_url="http://127.0.0.1:50050", headers=headers, timeout=60) as client:
    # 1. 音频 → ASR → Animus → 语音输出。上传文件字段为 file。
    # with open("report.wav", "rb") as f:
    #     response = client.post(base + "/audio", files={"file": ("report.wav", f, "audio/wav")})

    # 2. 文本 → Animus 组织回复 → 语音输出。
    response = client.post(base + "/text", json={"text": "请用一句话汇报：备份已完成，共 12 个文件。"})

    # 3. 直接表演 → CosyVoice + Avatar。按实际模型替换动作名。
    # response = client.post(base + "/performance", json={"segments": [
    #     {"text": "备份完成！", "actions": [{"type": "motion", "name": "wave"}]},
    #     {"text": "一共十二个文件。", "speed": 1.1},
    # ]})

    job = response.raise_for_status().json()  # HTTP 202：已入队，并不表示已经播完
    while job["status"] in ("queued", "running"):
        time.sleep(1)
        job = client.get(job["status_url"]).raise_for_status().json()
    print(job["id"], job["status"], job["stages"], job["reply"])
    if job["audio_url"]:
        wav = client.get(job["audio_url"]).raise_for_status().content
```

- 三个入口均跳过 KWS，与面板共享适配器、Animus 会话策略、串行队列和语音输出设置。音频和文本会进入当前配置的对话服务，可能读写已有会话和记忆；只向可信程序发放密钥。
- 表演必须包含 1–32 个 `segments`，每段必填非空 `text`，可选 `voice`、`speed`（0.5–2.0）和最多 4 个 `actions`（`type` 为 `motion` 或 `expression`，`name` 为当前 Avatar 支持的名称）。不经过 ASR 或 LLM，不受对话的“边生成边说”和时间线开关影响。遵守动态音色、语速、形象同步和动作开关；不支持的音色或动作会被过滤。手动模式只合成；Avatar 未就绪时仍可生成 WAV。`segments` 返回实际合成计划与时间，`avatar_active` 和 `audio_output` 表示形象及播放路径。
- `GET /api/reports/v1/runs/{id}` 查询进度，`GET /api/reports/v1/runs/{id}/audio` 下载合成 WAV。只允许查询当前密钥提交且仍保留的汇报，不能读取其他本机运行。`failed` 时查看 `stages`，在面板“运行记录”按 ID 查看具体错误。API 管理按类型统计已受理且仍保留的运行，最近 50 条显示来源 IP、时间、ID 和状态；不计拒绝请求或查询次数。保留数量由 `retain_runs` 控制。
- 音频遵守 `max_audio_mb`，文本和合并台词遵守 `max_text_chars`。POST 需发送 `Content-Length`（常规文件或 JSON 会自动带上），JSON 上限 1 MiB。参数错误返回 400/422，缺失或无效密钥 401，未开启 403，结果不存在或过期 404，缺少长度 411，请求过大 413，已有 10 个排队或执行中的运行时返回 429。
- 开启 API 不会改变默认回环监听。跨机使用优先通过 HTTPS 反向代理**仅转发 `/api/reports/v1/`**，或在可信网络中通过 `--host 0.0.0.0` 监听并限制防火墙来源。不要将面板或下游服务暴露给公网。管理开关和重置密钥必须从本机回环地址访问。

## 面板 API 一览

未启用令牌时本地面板可直接调用。`role` 取值为 `wake`、`asr`、`llm`、`tts`、`avatar`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | SoulMate 存活检查，始终免鉴权 |
| GET | `/api/report-access` | 仅本机：外部开关、密钥预览、分类统计和最近 50 次汇报 |
| PUT | `/api/report-access` | 仅本机：`{"enabled": true}` 开启，`false` 关闭；首次开启返回 `key` |
| POST | `/api/report-access/rotate` | 仅本机：重置并返回新 `key`，不改变开关状态 |
| GET | `/api/config` | 读取脱敏配置、服务信息、`auth_required` 与固定条件 `event_options` |
| PUT | `/api/config` | 提交 `modules`/`pipeline`/`wake_words`/`event_phrases` 更新；校验成功后写入并热切换 |
| GET | `/api/adapters` | 五个角色的可用 kind、默认地址、`option_fields`、是否支持本地启动等面板元数据 |
| GET | `/api/status` | 模块健康、KWS 监听状态和运行数量汇总 |
| POST | `/api/wake-words/sync` | 把顶层 `wake_words` 写入本地 KWS 项目的关键词文件、重建关键词，并完整重启本地 KWS 服务进程；KWS 项目/生成失败返回 4xx/5xx，服务未运行/重启失败在 200 响应中给出 `warning` |
| GET | `/api/announcements` | 一次性交付待面板处理的播报，含 `output`、`audio_url` 与失败信息；轮询不会触发合成 |
| GET | `/api/announcements/{id}/audio` | 条件语句合成出的 WAV |
| POST | `/api/announcements/{id}/ack` | 页面确认已取得播报音频；关闭服务前会等待此确认 |
| POST | `/api/announcements/preview` | JSON `{"text": "..."}`，可带本次试听的 `voice`，用当前 TTS 合成 WAV |
| GET | `/api/modules/tts/studio` | 本机 Studio 状态；就绪时包含 `idle_seconds`、`busy` 和页面地址 |
| POST | `/api/modules/tts/studio/open` | 本机启动或复用 Studio，`idle_seconds` 仅接受 `600`（默认）或 `0`；返回 `starting` 时用上面的 GET 等待就绪；旧 Full 返回 WebUI 地址 |
| POST | `/api/modules/tts/studio/stop` | 本机请求 Studio 正常关闭，忙或身份不匹配时返回 409；不关闭 Runtime 或 Full |
| POST | `/api/modules/{role}/test` | 立即执行模块健康检查，返回延迟与详情 |
| GET | `/api/modules/{role}/remote` | 读取远端信息（KWS 内核与阈值、Animus provider/人格/会话、CosyVoice 音色与显存搬运状态、Avatar 展示状态/动作等） |
| PUT | `/api/modules/wake/remote` | 更新 KWS 的 `speaker_threshold`、`wake_threshold`、`auto_transcribe` |
| POST | `/api/modules/avatar/display` | `{"mode":"web"}` 或 `{"mode":"desktop"}`；返回 `ok, applied, mode, message`。仅保存时 `applied=false`，切换失败返回 502 和详情 |
| POST | `/api/modules/{role}/actions` | 远端动作：KWS `restart`/`enable`/`disable`；Animus `switch_persona`/`set_default_model`/`reset_latest_session`；CosyVoice `offload`/`load`（`load` 可带 `force: true`）；Avatar `enter`/`leave`/`stop`/`action`（`action` 需带 `name`） |
| POST | `/api/modules/{role}/stop` | 仅停止该模块匹配的本机进程，返回 `ok`、`state`、`pids` 和 `message`；未运行时为 `not_running` |
| POST | `/api/modules/{role}/restart` | 校验后按已保存配置重启本机模块，返回 `ok`、`stop` 和 `launch`；不支持或端口未释放时返回 400 |
| POST | `/api/modules/{role}/launch` | 按当前已保存的模块配置拉起本地项目为独立进程，返回 PID、日志路径与启动结果；不支持或路径/运行时错误返回 400 |
| POST | `/api/modules/start-all` | 一键启动五个角色中所有可本地启动的项目，返回逐个模块的结果；不支持本地的模块标记为跳过 |
| POST | `/api/modules/stop-all` | 一键关闭端口和命令行特征匹配到的本地模块进程，返回逐个模块的结果；远程主机或不支持本地的模块跳过/报错 |
| POST | `/api/shutdown` | 请求退出 SoulMate 服务；仅在通过 `python -m soulmate` 启动且接入关闭回调时可用，先确认再返回，约 0.3 秒后退出 |
| POST | `/api/pipeline/audio` | `multipart/form-data` 上传 `file`，创建从 ASR 开始的运行 |
| POST | `/api/pipeline/text` | JSON `{"text": "你好"}`，跳过 ASR 创建运行 |
| GET | `/api/runs?limit=50&offset=0` | 按时间倒序列出运行（`limit` 1–200）并返回汇总 |
| GET | `/api/runs/{run_id}` | 单条运行（阶段、转写、回复、错误） |
| GET | `/api/runs/{run_id}/audio` | 合成回复 WAV；未完成或不存在返回 404 |
| GET | `/api/runs/{run_id}/input` | 输入音频；文本运行没有该文件 |
| GET | `/api/docs` | Swagger UI；`/api/openapi.json` 为 OpenAPI 描述 |

提交音频/文本会立即返回 `queued` 运行，执行在后台进行；面板通过 `/api/runs` 轮询最终状态。非法请求体或超范围参数返回 4xx。

## 可选访问令牌

设置非空 `SOULMATE_ACCESS_TOKEN` 并重启后，面板 API 要求 `X-SoulMate-Token: <token>`；未设置时仅允许本机访问。`/api/health`、`/api/docs`、`/api/openapi.json` 仍公开，`/api/reports/v1/` 只接受独立的汇报密钥。静态资源（`/`、`/index.html`、`/static/...`）不要求令牌，页面仍能打开，但 API 请求收到 401 后会弹出“需要访问令牌”；输入的令牌保存在浏览器 `localStorage`，换浏览器/退出后需重新输入。

这是共享令牌，不是多用户账户或权限系统；它不加密 HTTP，也不保护静态页面内容。默认只监听 `127.0.0.1`；确需跨机访问时请设置令牌并放在可信网络或带 TLS 的反向代理后。

## 测试与实机验证

- `pytest` 已包含在 `requirements.txt`，测试位于 `tests/`。在仓库根运行 `python -m pytest -q`。`tests/test_core.py` 覆盖配置默认值/校验/脱敏/损坏备份、唤醒词词表迁移与校验、KWS 关键词同步与失败回滚、KWS 服务重启路径与未运行提示、条件语句校验与本机系统播报/浏览器回退、音频辅助与唤醒词剥离、HTTP API 与元数据、文本/音频管线成功路径、流式 TTS/系统播放器、输入校验、失败阶段归属、停用模块、串行执行、运行裁剪、KWS 监听器游标与录制入队、访问令牌保护、本地启动配置迁移/启动命令构建/独立进程日志/模块进程发现与停止/启动自动拉起/一键启动关闭、`/launch` 接口校验和面板退出服务回调，以及 Avatar 适配器健康与命令、启动/退出条件播报改走 Avatar 的入场与离场编排、对话 avatar 能力下发与语音/动作覆盖、本地启动的运行时环境变量、Avatar 独立页面地址判定、启动时等待自动打开的渲染页，以及无独立渲染页时启停条件播报直接回退主机扬声器；分句合成覆盖“第二段尚未合成时首段已下发并播放”、失败段独立重试、Avatar 浏览模式的逐段播放、时间线与 PCM 独立配置、关闭预合成、仅手动回放，以及分句规则和 WAV/PCM 解析。自动化测试不启动五个外部服务，也不能替代真实联调。
- **2026-12-17 面板验证**：补齐并打通面板前端（此前 `app.js` 与样式尾部未装配完成），使用无头 Chrome 实际加载面板，验证了总览、语音实验、模块管理、运行记录四个视图、令牌弹窗、模块配置表单热切换与文本提交；无浏览器脚本错误。运行记录现在同时显示各阶段耗时、输出音频与输入音频回放。
- **2026-12-18 本地启动验证**：使用隔离数据目录和一个示例 ASR 项目验证了模块管理页的本地启动区域：项目路径/绑定地址/运行时字段、修改绑定端口时自动同步 Base URL、点击“启动本地模块”后拉起独立进程并显示 PID、日志路径与日志尾部；期间无浏览器脚本错误。
- **2026-12-16 实机验证记录**：四个真实本地服务同时启动并可用；文本输入走通 `Animus → CosyVoice`；使用 KWS 实际录制的音频走通 `KWS 录音 → ASR → Animus → CosyVoice`。相关运行均为 `succeeded`，可在面板“运行记录”或本地 `data/runs/` 查看（数据目录不入库）。
- **2026-12-20 Avatar 实机验证**：使用隔离数据目录、真实 SoulMate 与真实 Avatar（TTS 用本地 mock，吞掉 LLM/KWS/ASR），在无头 Chrome 中通过 CDP 驱动并截图，验证了 Avatar 独立渲染页的入场/语音/离场等状态流转。随后按需求移除了 SoulMate 面板中的 Avatar iframe：面板不再内嵌虚拟形象，Avatar 仍由独立页面控制。另有 Avatar 自身的 9 项 `node --test` 和真实浏览器 Live2D 渲染回归。Animus 的 `60` 项 `node --test` 同时通过。尚未覆盖真实 LLM（Animus 返回 `<avatar>` 控制块）与真实 TTS 的整链联调。
- **2026-12-20 启动自动打开 Avatar 页验证**：用临时端口/数据目录和记录打开地址的浏览器桩启动 SoulMate（`--open`），确认同时打开面板和 Avatar 独立页；`pytest` 新增用例覆盖“启动事件等待自动打开的渲染页接入”和“独立页未打开时回退主机”。临时实例已关闭。
- **2026-12-20 Avatar 分句合成验证**：`pytest` 新增用例用“第二段合成被门控”的 Fake TTS 验证第二段尚未完成时首段已下发并播放；同时覆盖首段/后续段失败回退完整合成、浏览器模式逐段播放、关闭流式开关回退单次完整 WAV，以及分句规则和 WAV/PCM 解析。临时目录中的分段 WAV 在播放后清理，最终合并音频由 `/api/runs/{id}/audio` 回放。

## 故障排查

| 现象 | 先检查 | 处理 |
| --- | --- | --- |
| CosyVoice 报没有保存音色 | `/api/voices` 是否为空；kind 是否为 `cosyvoice` | 在 CosyVoice WebUI 保存音色，面板选择该音色（或确认留空会自动选第一个）；核对 50000 端口 |
| KWS 唤醒后没有新运行 | watcher 是否 `watching`、监听是否启用；KWS `/api/state` 的内核、唤醒词和声纹 profile | 切回 `kws` 并保存；在 KWS WebUI 注册声纹、检查唤醒词/阈值；确认有未被拒绝的 `recording_saved` 事件 |
| 转写仍带唤醒词 | `wake_words` 与 KWS 唤醒词是否一致；录音是否包含唤醒词；转写是否以该词开头 | 对齐词表并执行“同步并重启 KWS”；必要时让 KWS 录音包含唤醒词；同音错字不会被去掉 |
| 改了词表 KWS 还在用旧唤醒词 | 是否只点了“重启内核”；KWS `/api/state` 的 `wake_words` 是否仍是旧值 | 内核重启不会重载关键词检测器；请用“同步并重启 KWS”或手动完整重启 KWS 服务进程 |
| 条件语句不播放 | 检查「语音输出」的播放方式、面板自动播放和 TTS 状态 | 手动模式请到运行记录回放；浏览器模式检查 Avatar 或面板顶部的播放按钮 |
| 回复音频不自动播放 | `tts_playback` 是否为 `browser`；运行记录里的 `audio_output` / `playback_error`；「语音输出 → 面板自动播放（备用）」开关和浏览器自动播放权限 | 默认 `system` 由主机系统播放器播放，无需浏览器；系统播放失败时会回退浏览器，勾选备用开关并与页面交互一次；仍被拦截时点击音频播放 |
| 模块 loading/offline | 各服务健康地址、模型是否加载、`base_url` | 等模型加载完；核对下游日志和端口；SoulMate 本身无需重启 |
| 启动/退出时没有虚拟形象 | `avatar` 模块是否启用、Avatar `/api/health` 是否在线、Avatar 网页或桌面端是否已就绪；是否配置了启用的“启动服务”“退出服务”语句 | 先启动本地 Avatar 模块；用 `start.bat` / `--open` 启动 SoulMate（会按偏好打开显示端），或在浏览器单独打开 Avatar 页面；配置对应条件语句；查看 `data/logs/avatar.log` 与运行记录里的 `avatar_error` |
| Avatar 不显示动作 | `avatar.config.json` 的 `actions` 与 `GET /api/modules/avatar/remote` 的动作列表 | 模型不支持的动作会被忽略；在 Avatar 配置里补动作后重启 Avatar 模块，SoulMate 会重新读取能力 |
| 改端口/地址不生效或冲突 | 是否改的是面板 `base_url`；50050 或下游端口是否被占用 | `.env` 五个 URL 只作首次配置；换 SoulMate 端口用 `--port`，换下游地址在面板改 |
| 401 或保存失败 | 令牌是否正确保存；返回的错误；是否有运行在进行 | 用侧栏“访问令牌”重输，改 `.env` 后重启；400 多为地址/数值校验，保存需等待当前运行的串行锁 |

## 许可与致谢

SoulMate 以 MIT 许可发布，见 [LICENSE](LICENSE)；Copyright (c) 2026 PenguinDIY。五个被接入的模块是独立项目，不在本仓库中，使用前请查看各自 README 与许可证：[KWS](https://github.com/PenguinDIY/KWS)、[ASR](https://github.com/PenguinDIY/ASR)、[Animus](https://github.com/PenguinDIY/Animus)、[CosyVoice](https://github.com/PenguinDIY/CosyVoice)（本地部署分支；上游为 [QwenAudio/CosyVoice](https://github.com/QwenAudio/CosyVoice)）、[Avatar](https://github.com/PenguinDIY/Avatar)（包含 Live2D Cubism 组件，遵循其各自的许可条款）。

SoulMate 使用 FastAPI、Uvicorn、HTTPX、python-dotenv、python-multipart、pytest 等开源依赖，各自遵循自己的许可证。SenseVoiceSmall、Fun-CosyVoice3、ERes2Net、Silero VAD 等模型或权重同样有各自的许可条款；本项目不包含也不重新分发这些模型权重。
