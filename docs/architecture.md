# SoulMate 架构说明

SoulMate 是五个独立服务之间的**编排层**：KWS、ASR、Animus、CosyVoice、Avatar 各自运行、持有模型并通过 HTTP 暴露接口；SoulMate 负责适配器、配置、KWS 监听、串行管线和本地持久化。本文描述这些边界以及扩展方式；使用说明见 [README](../README.md)。

## 运行时组件

| 组件 | 默认地址 | 职责 |
| --- | --- | --- |
| SoulMate（FastAPI/Uvicorn） | `http://127.0.0.1:8787` | 管理面板、REST API、适配器与配置、运行队列、KWS 监听器、JSON/音频存储 |
| KWS | `http://127.0.0.1:50020` | 唤醒词、声纹注册与校验、保存录音、事件日志 `/api/events`、录音 `/api/recordings/{id}/audio` |
| ASR | `http://127.0.0.1:50010` | 本地语音转写，兼容 OpenAI 转写端点 |
| Animus | `http://127.0.0.1:7788` | 流式对话、Provider/模型、人格、会话与长期记忆 |
| CosyVoice | `http://127.0.0.1:50000` | 已保存音色的流式 PCM / WAV 合成，音色列表 `/api/voices` |
| Avatar | `http://127.0.0.1:50030` | 浏览器 Live2D 渲染页与 HTTP + SSE 控制内核；入场/离场动画、语音口型、表情与动作 |

SoulMate 进程内主要有六块：`app.py`（FastAPI 与鉴权）、`SettingsStore`（配置）、`PipelineManager`（适配器、运行、监听、条件播报与存储）、`launcher.py`（本地模块启动命令与独立进程拉起）、`keywords.py`（把唤醒词词表同步成 KWS 关键词文件）和 `playback.py`（系统级 WAV 播放与流式 PCM 播放）。HTTP 请求处理与后台运行共用同一个事件循环。所有下游调用由 `httpx.AsyncClient` 发出，适配器显式设置 `trust_env=False`，本地服务流量不经过系统代理。

## 请求生命周期

面板录音/上传与 KWS 监听最终都调用 `PipelineManager.submit_audio()`；面板文本调用 `submit_text()`。音频提交同步校验大小并把输入落到 `data/audio`，文本提交校验字符数；两者都会创建 `queued` 运行、写入 `data/runs`，再以 `asyncio.create_task` 启动执行并立即返回。下面的时序图展示语音路径；文本路径跳过 ASR，直接进入 LLM。

```mermaid
sequenceDiagram
    autonumber
    participant S as SoulMate
    participant K as KWS
    participant A as ASR
    participant L as Animus
    participant C as CosyVoice
    participant P as 管理面板

    Note over S: KWS 监听器按轮询取得事件（细节见后文）
    S->>K: GET /api/events?after=cursor
    K-->>S: 事件（recording_saved）
    S->>K: GET /api/recordings/{id}/audio
    K-->>S: WAV 录音
    S->>S: submit_audio()，写入输入音频和 queued 运行
    S->>A: POST /v1/audio/transcriptions
    A-->>S: 转写文本
    Note over S: strip_wake_prefix()（可选），随后进入串行锁
    S->>L: POST /api/chat（SSE，按 session_mode 选择会话）
    L-->>S: delta / reasoning / done 事件
    S->>C: POST /api/tts（spk、speed、format=wav）
    C-->>S: WAV
    S->>S: 写入 output.wav、run 状态 succeeded
    loop 面板轮询
        P->>S: GET /api/runs
        S-->>P: 运行状态、转写、回复
    end
    P->>S: GET /api/runs/{id}/audio
    S-->>P: 合成 WAV
    P-->>P: 显示回复并播放
```

文本入口在创建运行时把 ASR 阶段标为 `skipped`。KWS 录制的元数据会随输入保存，但管线仍会对音频执行自己的 ASR 阶段（KWS 的 `auto_transcribe` 不代替这一步）。提交接口不等待执行结果；前端依赖 `/api/runs` 轮询以及每个阶段写入的信息。启用 Avatar 且其独立渲染页就绪时，TTS 阶段按句分段（见 Avatar 一节），第一段合成后即开始播放/口型；Avatar 不在关键路径上，未启用、离线或没有独立渲染页时回退到主机流式 PCM/浏览器完整 WAV 播放。

## 适配器层

`adapters/base.py` 定义 `BaseAdapter`、`OptionField`、统一的错误 `AdapterError` 和结果类型 `HealthResult`、`ASRResult`、`LLMResult`、`TTSResult`。适配器不直接依赖 `SettingsStore`，只接收配置字典；HTTP 共性集中在基类：`_request()` 统一拼接 base URL、附加 `Authorization: Bearer <api_key>`（如有）、把超时和网络错误翻译为 `AdapterError`；`_get_json()`、`_get_bytes()` 处理 JSON 与二进制；`client()` 懒创建连接池，`aclose()` 关闭。`_timeout()` 优先读取选项里的 `timeout_seconds`。默认 `health()` 请求 `GET /`；默认 `remote_state()` 只返回健康结果。

| 角色 | 管线调用 | 适配器需要/可选实现 |
| --- | --- | --- |
| `wake` | 监听器调用 `baseline_cursor()`、`poll(cursor)` | 返回 `PollResult(cursor, recordings, errors)`；`supports_watch` 为真才会启动监听；KWS 另有 `remote_state`/`remote_update`/`remote_action` |
| `asr` | `transcribe(audio, filename, content_type)` | 返回 `ASRResult`；本地 kind 用 `/v1/audio/transcriptions`，`openai_asr` 用 `/audio/transcriptions` |
| `llm` | `chat(message, *, on_delta=None, avatar=None)` | 返回 `LLMResult`；Animus 通过 SSE 解析 `meta`/`delta`/`reasoning`/`avatar`/`done`/`error`/`state`/`memory`，`on_delta` 累积流式回复；传入 `avatar` 能力时把 Avatar 动作列表和 TTS 音色编成提示词，返回的 `avatar` 指令包含 `speech`/`actions`；`openai_llm` 非流式、不支持 avatar |
| `tts` | `synth(text, *, voice=None, speed=None)` | 返回 `TTSResult(audio, content_type)`；`voice`/`speed` 可由 LLM 的 avatar 指令覆盖；CosyVoice 在未指定音色时先调用 `/api/voices` 取第一个，并校验 WAV 的 RIFF 头；可选实现 `synth_stream(text, *, voice=None, speed=None)` 异步逐块产出 `TTSChunk(audio, sample_rate)`（CosyVoice 用 `/api/tts` 的 `stream: true` / `format: "pcm"`） |
| `avatar` | `display_ready()`、`command(payload, wait=True, timeout=...)` | 返回 `HealthResult`/`State`/`Capabilities`；把 `enter`/`speak`/`leave`/`action`/`stop` 转发到 Avatar `/api/command`；`supports_remote` 提供远端展示与 `enter`/`leave`/`stop`/`action` 动作 |

`wake.KWSWakeAdapter` 的 `remote_update()` 只接受 `speaker_threshold`、`wake_threshold`、`auto_transcribe`；`remote_action()` 支持 `restart`、`enable`、`disable`。Animus 的 `remote_state()` 汇总 `/api/providers`、`/api/personas`、`/api/persona`、`/api/sessions`；动作包括 `switch_persona`、`set_default_model`、`reset_latest_session`。CosyVoice 的 `remote_state()` 返回音色列表与 `/api/health` 中的 `offload` 状态，`remote_action()` 支持 `offload`、`load`（`load` 可带 `force`），分别转发到 CosyVoice 的 `POST /api/offload`、`POST /api/load`。`manual` 唤醒仅有健康检查，不实现轮询。Avatar 的 `remote_state()` 汇总 `/api/health`、`/api/state`、`/api/capabilities`，`remote_action()` 支持 `enter`（可带 `force`）、`leave`、`stop`、`action`（需 `name`），分别转发到 Avatar 的 `/api/command`。

适配器通过 `adapters/__init__.py` 的 `KINDS` 注册，并用 `ROLE_META` 提供角色标签和默认 kind。`role_metadata()` 根据类和 `option_fields()` 自动生成 `/api/adapters` 的元数据与面板表单结构。`create_adapter()` 是唯一按 `role + kind` 实例化适配器的入口。每个 kind 的 metadata 还包含 `launch.supported`、`launch.project_hint`、`launch.host_supported`，供面板显示本地启动能力。

## Avatar 虚拟形象

Avatar 是唯一一个不属于每轮语音请求必经阶段的角色：它在 `ROLE_ORDER` 中排在最后，只有 `avatar`/`avatar` kind，不进入 `STAGE_KEYS`（`input`/`asr`/`llm`/`tts`）。SoulMate 在三个位置使用它：

- **独立渲染页**：SoulMate 面板不再内嵌 Avatar。虚拟形象由 Avatar 自己的浏览器页面（默认 `http://127.0.0.1:50030`）渲染；用 `--open` 启动时，`__main__` 会读取配置并在打开面板的同时安排打开该页面（先等待 `/api/health` 可达，再在新标签页打开）。页面通过 SSE 连接内核，模型加载完成后调用 `/api/ready` 声明就绪，没有渲染页时指令在内核队列里等待或过期。若没有自动打开独立页面，SoulMate 的启动/退出条件播报直接回退到主机播放。
- **启动/退出条件播报**：`PipelineManager._play_avatar_announcement()` 在 `_play_announcement_locally()` 合成出 `service_start`/`service_stop` 的 WAV 后被调用。启动时等待 Avatar 服务（自动拉起后最多 `_AVATAR_SERVICE_WAIT`=6 秒）；当本次启动已安排打开独立页面（`avatar_display_expected`）时，再等待渲染页接入（`_AVATAR_DISPLAY_WAIT`=10 秒），否则立即回退。页面就绪后发送 `enter`（`force: true`，最多 `_AVATAR_STARTUP_WAIT`=10 秒等待确认），再用 `asyncio.create_task` 发送带 WAV 与文本的 `speak`（`muted: true`，超时按音频时长 + 20 秒），同时仍在本机系统播放器播放同一 WAV；任一环节不可用或未确认就返回 `None`，回退到普通本机播放。退出时要求 `display_ready()`（`/api/state` 的 `ready_clients > 0`），发送 `leave`（带 WAV 与文本），等浏览器做完告别动作、说完并走出界面并 `ack` 后才返回；`__main__.SoulMateServer.shutdown()` 的 `announce_service_stop()` 会等这条路径结束再关闭 Uvicorn。
- **对话回合**：`_avatar_chat_context()` 读取 `/api/capabilities` 的 `actions` 与 TTS 音色列表，作为 `avatar` 参数传给支持 `supports_avatar_control` 的 LLM 适配器（`AnimusAdapter`）；`_execute_inner()` 读取 `LLMResult.avatar`，把 `speech.text` 作为合成文本、`speech.voice`/`speech.speed` 作为 TTS 覆盖，写入 run 的 `avatar` 字段。Avatar 模块启用且 `display_ready()` 为真时：若 `tts_streaming=true`，`_execute_inner()` 用 `split_speech_segments()` 切分 `reply_for_speech`（`split_speech_segments()`，句末标点优先，长句再按逗号/冒号切分或按字符硬切，每段不超过 60 字符、最多 24 段）；先合成第一段并立即以 `speak` 指令（`muted` 取决于 `tts_playback`，`actions` 只随第一段，`text` 为完整合成文本）发给 Avatar，`tts_playback=system` 时主机同时播放该段。`_segmented_avatar_speech()` 的后台任务在第一段播放期间继续合成后续段；之后逐段下发 `speak` 并等待前一段确认，最后把各段 PCM 合并写入 `<run>.output.wav`。`tts_streaming=false` 时仍按旧路径合成完整 WAV 并只下发一次 `speak`。`tts_playback=system` 时主机照常播放、Avatar 静音只做口型；`tts_playback=browser` 且各段均确认成功时 `run["audio_output"]="avatar"`，否则保持 `system`/`browser`，确认失败记录 `run["avatar_error"]`。首段或后续段合成失败会回退到单次完整合成（已播出的部分可能重播），并记录 `run["tts_segment_fallback"]=true`。run 额外字段：`avatar_active`、`avatar`（`speech_text`/`voice`/`speed`/`actions`）、`avatar_error`、`tts_segmented`、`tts_segments`、`tts_segment_fallback`。

## 本地模块启动

模块配置除适配器 `kind`、`base_url`、`options` 外还有一个 `launch` 对象：`project_path`、`host`、`port`、`runtime_path`。`launcher.LAUNCH_SPECS` 为 `wake/kws`、`asr/asr`、`llm/animus`、`tts/cosyvoice`、`avatar/avatar` 五种本地 kind 声明项目标记文件、启动模式、路径提示和 `process_pattern`（分别匹配 `kws.server`、`app.server`、`src/server.js`、`webui.py`、`src/server.js`）；`build_launch_command()` 校验项目目录、标记文件、绑定地址和运行时，并生成具体命令：

- KWS：PowerShell `scripts/start-kws.ps1 -HostAddress <host> -Port <port> -NoBrowser`；
- ASR：PowerShell `scripts/start-asr.ps1 -HostAddress <host> -Port <port>`；
- Animus：执行 `<runtime_path>/node src/server.js`，并用环境变量 `ANIMUS_HOST` / `ANIMUS_PORT` 设置绑定地址；`runtime_path` 留空时从 `PATH` 和常见安装目录查找 `node`；
- CosyVoice：PowerShell `local/start-webui.ps1 -Port <port>`。上游脚本固定监听 `0.0.0.0`，`host` 只用于生成访问地址；
- Avatar：与 Animus 相同，执行 `<runtime_path>/node src/server.js`，用环境变量 `AVATAR_HOST` / `AVATAR_PORT` 设置绑定地址。

`POST /api/modules/{role}/launch` 调用 `PipelineManager.launch_local_module()`，再交给 `launcher.launch_module()`。模块进程以脱离 SoulMate 生命周期的独立方式启动（Windows 使用 `CREATE_NO_WINDOW + CREATE_NEW_PROCESS_GROUP`，并在允许时尝试 `CREATE_BREAKAWAY_FROM_JOB` 脱离调用方的 job；POSIX 使用 `start_new_session`），stdout/stderr 直接重定向到 `data/logs/<role>.log`，不使用管道；SoulMate 只短暂持有 `Popen` 句柄并启动 daemon 线程回收退出状态，不会在 SoulMate 退出或配置热切换时主动终止它们。接口短暂等待后返回 `state`（`running`/`exited`）、PID、退出码、日志路径和日志尾部。`openai_*` 和 `manual` kind 不可本地启动。

`POST /api/modules/start-all` 与 `stop-all` 分别调用 `PipelineManager.start_all_local_modules()` / `stop_all_local_modules()`，按 `ROLE_ORDER` 逐个处理并返回每项 `{role, ok, skipped, message}`（启动成功项还带 `launch`）。关闭时 `stop_local_module()` 要求配置为本机地址，调用 `launcher.find_service_processes(port, spec.process_pattern, project_path)`：只匹配 Python/Node 进程，且必须监听该端口或命令行同时匹配模块特征/项目路径和 `--port`，用于清理重复或残留实例；随后 `stop_local_processes()` 结束进程并返回 PID。不支持本地启动的 kind 会跳过，端口不匹配时不会结束其它服务。启动和关闭仍不保存进程状态，也不会在退出时自动关闭模块。

SoulMate 的 lifespan 在 `manager.start()` 之后、发出 `service_start` 条件播报之前调用 `PipelineManager.auto_launch_local_modules()`（受 `pipeline.auto_launch_modules` 控制，默认 `true`）。该函数按 `ROLE_ORDER` 过滤：未启用、kind 不支持本地启动、`launch.host` 不是本机地址（允许 `127.0.0.1`/`localhost`/`::1`/`0.0.0.0`/`::`）、端口无效、未配置项目路径或项目目录不存在的模块都标记为 `skipped`；通过的模块先用 `_tcp_listening()` 做 0.4 秒 TCP 探测，端口已监听则记为 `already_running`，否则调用与手动启动相同的 `launch_local_module()`。结果保存在 `_auto_launch_results` 并暴露在 `GET /api/status` 的 `auto_launch` 字段。探测只判断端口是否监听，不等待模型加载完成，也不接管已有进程；启动失败不会阻止 SoulMate 继续启动。

`POST /api/shutdown` 读取 `app.state.request_shutdown` 回调（由 `__main__.py` 注入 `setattr(server, "should_exit", True)`），延迟约 0.3 秒触发 Uvicorn 退出；退出时 `SoulMateServer.shutdown()` 在关闭连接前播放退出条件语句。没有该回调的宿主机（例如测试客户端或未接入的其它 ASGI 宿主）返回 400。

## 配置：校验、脱敏与热切换

- **加载与规范化**：`SettingsStore` 首次启动写入默认配置；已有文件经 `normalize_config()` 校验，加载时五个 role 之外的模块键会被忽略，`PUT` 更新时未知角色键则被拒绝；未知选项键被忽略，缺失字段使用默认值或当前值。每个 kind 的选项类型由 `OptionField` 声明并逐一校验：`text`/`textarea`、`boolean`（接受 true/false 等字符串）、`number`（范围与整数转换）、`select`、`list`（逗号/换行或数组）。非 `manual` 的 base URL 必须为 http/https；管线参数范围在 `DEFAULT_PIPELINE` 中固定（`retain_runs` 1–1000、`max_audio_mb` 1–200、`max_text_chars` 100–20000），`tts_streaming`/`auto_launch_modules` 为布尔值，`tts_playback` 只接受 `system` 或 `browser`。
- **唤醒词词表**：`wake_words` 是配置顶层列表（最多 50 个、每个不超过 64 字符；不能含 `@`/`#`/`:` 或换行），默认 `["你好小智"]`；旧的 `modules.wake.options.wake_words` 在加载或更新时迁移到顶层。`strip_wake_prefix()` 使用这份词表，而不是适配器选项。`app.py` 的 `/api/wake-words/sync` 调用 `keywords.sync_kws_keywords()`：校验本地 KWS 项目的 `scripts/build-keywords.ps1` 与 `config/`，把词表写成 `config/keywords_raw.txt` 的 `词语 @标签` 行，以子进程运行 `build-keywords.ps1` 生成 `config/keywords.txt`；任一步失败都会把两个文件恢复为原内容。生成成功后 `PipelineManager._restart_local_kws_service()` 用 `launcher.find_kws_processes(port)` 找出属于该端口/命令行的 `kws.server` 进程（含可能残留的重复进程），用 `stop_local_processes()` 结束它们，再通过项目启动脚本重新拉起 KWS，并用 `/health` 等待就绪。**不能只调用 KWS 的 `/api/kernel/restart`**：它复用已缓存的 `WakeWordDetector`，不会重读 `keywords.txt`。服务未运行、重启后立即退出或 30 秒内未就绪时，文件仍保持更新，响应会带 `warning`。
- **条件语句**：`event_phrases` 是配置顶层列表（最多 100 条；每条含 `event`、`text`、`enabled`）。`announcements.py` 中的 `EVENT_DEFS` 定义 `service_start`、`service_stop`、`tts_offload`、`tts_load` 四个固定条件；`event` 必须在集合内，`text` 非空且不超过 500 字符。`PUT /api/config` 对提交的整张表严格校验并替换；加载旧配置时，已移除条件的条目会被静默丢弃，避免旧数据触发配置损坏备份；`GET /api/config` 另外返回 `event_options` 供面板按条件分组渲染，每组内部自行新增/删除语句。
- **模块更新**：`_apply_module()` 在 kind 变化时按新 kind 重建默认选项并保留旧 `api_key`，在 kind 不变时以当前选项为底覆盖提交值；`api_key` 留空表示不变，`clear_api_key: true` 才清空。地址去掉尾斜杠。
- **本地启动配置**：`_apply_module()` 同样合并校验 `launch`；没有 `launch` 的旧配置在加载时从 `base_url` 推导 `host`/`port` 并补全。`project_path` / `runtime_path` 只做字符串规范化，实际存在性和可启动性在启动时校验；`host` 必须是 IP 或主机名，`port` 为 1–65535。修改 `launch` 不会停止已启动的模块进程。
- **写入**：配置先写 `config.json.tmp` 再原子替换，并尝试 `chmod 600`；解析失败时把旧文件改名为 `config.broken-<时间戳>.json`，再用默认配置继续启动。
- **脱敏**：`public_config()` 移除真实 `api_key`，只返回 `has_api_key` 与 `api_key_preview`（少于 12 字符显示至多 8 个圆点，否则首 4 位 + `…` + 末 4 位）。
- **热切换**：`PUT /api/config` 先调用 `store.update()` 保存，再调用 `manager.apply_config()`：预先构建全部新适配器 → 停止 KWS 监听器 → 等待运行锁 → 替换配置和适配器 → 关闭旧适配器 → 重新裁剪运行 → 启动监听器。因此新配置不会中断正在运行的一轮（它等锁释放），旧适配器也不会在仍有阶段使用时被关闭。配置持久化发生在应用之前；如果应用阶段抛错，HTTP 返回 500，文件中的值已是新配置。

## KWS 监听器与游标

监听任务由 `_start_watcher()` 在 `wake.enabled` 为真、适配器 `supports_watch` 为真且服务未关闭时创建；启动、热切换配置都会重建任务。游标保存在监听任务内，并镜像到内存 watcher 状态供 `/api/status` 展示；不写入配置或运行记录。

```mermaid
sequenceDiagram
    autonumber
    participant M as PipelineManager 监听任务
    participant AD as KWSWakeAdapter
    participant K as KWS

    M->>AD: baseline_cursor()
    AD->>K: GET /api/events?after=0&limit=1
    K-->>AD: events / last_id
    AD-->>M: 初始 cursor = 最后一条事件 ID（无事件则 last_id）
    loop 每 max(0.2, poll_interval) 秒
        M->>AD: poll(cursor)
        AD->>K: GET /api/events?after=cursor&limit=200
        K-->>AD: events 与 last_id
        alt last_id 小于 cursor（KWS 事件日志重置）
            AD->>K: GET /api/events?after=0&limit=200
            K-->>AD: 从 0 开始的事件
        end
        opt 每个 recording_saved、accepted 非 false 且带录音 ID
            AD->>K: GET /api/recordings/{id}/audio
            K-->>AD: WAV 或错误
        end
        AD-->>M: PollResult(next_cursor, recordings, errors)
        M->>M: 更新 watcher 状态；逐条 submit_audio()；推进 cursor
    end
```

- 基线读取失败时任务进入 `error` 并稍后重试；一旦取得基线，循环只拉取 `after=cursor`。因此**启动前积压的录音不会被补播**，保存配置或重启会重新取基线，切换期间的录音也会跳过。
- `next_cursor` 是本批最后一条事件 ID；没有事件时用响应的 `last_id`。只在事件类型为 `recording_saved`、`accepted` 不是 `false` 且存在录音 ID 时下载音频；下载失败的 ID 记入 `errors`，但游标仍推进，失败的旧录音不会重试。
- 监听器把 `state`（`starting`/`watching`/`error`）、`cursor`、`last_poll_at`、`last_event_at`、`last_error`、`triggered` 暴露给 `/api/status`。每收到可提交录音会更新 `last_event_at` 和 `triggered`；拉取结果中的 `errors` 会合入 `last_error`，单条音频异常和入队异常也写入 `last_error`。
- 取消监听任务使用 `asyncio.CancelledError` 直接传播；任务内部异常捕获后按有无基线等待 1 或 2 秒。停止服务时任务先被取消，再关闭适配器。

## 条件播报（固定操作事件）

`PipelineManager.trigger_event(event)` 在固定操作点调用：`app.py` 的 lifespan 在启动完成时发出 `service_start`；退出由 `__main__.py` 的 `SoulMateServer.shutdown()` 在 Uvicorn 关闭客户端连接**之前**调用 `announce_service_stop()` 发出 `service_stop`（lifespan 结束时再做一次幂等兜底，供不经该服务器类的其他宿主使用）；`POST /api/modules/tts/actions` 在 `load` 动作成功且 `changed` 不为 `false` 时发出 `tts_load`。有匹配且启用的配置条目时，随机选一条生成内存中的 announcement 记录。

`tts_offload` 在 `offload` 动作前由 `app.py` 检查当前模型确实在显存后调用 `PipelineManager.prepare_event_announcement()` 只合成不播放；动作成功且 `changed` 不为 `false` 时再用 `play_prepared_announcement()` 播放已缓存的 WAV。因此释放显存的播报不会通过 `/api/tts` 把模型重新加载回显存。自动换出（空闲或全屏游戏保护）不经过这条动作路径，不触发该条件。

`service_start`/`service_stop` 的播放若由 Avatar 接管（见上文 Avatar 虚拟形象一节），`_play_avatar_announcement()` 返回 `True` 或 `False`，调用方不再走普通路径；返回 `None` 表示 Avatar 不可用或未确认，回退本机播放/浏览器回退。`tts_offload`/`tts_load` 不会发给 Avatar。

播报默认走**系统级播放**：`trigger_event()` 为启动等事件创建一个后台任务，`announce_service_stop()` 则同步等待，`play_prepared_announcement()` 直接播放已经合成的 WAV；它们都通过 `_play_record_locally()`/`_play_announcement_locally()` 在 `_announcement_lock` 下调用当前 TTS 适配器（超时 15 秒）合成并把 WAV 写到 `data/audio/announce-<id>.wav`，再通过 `playback.play_wav_file()` 在运行 SoulMate 的主机上播放（Windows 用 `winsound`，其它平台用 `aplay`/`paplay`/`afplay`/`ffplay`）。退出播报会等待本机播放结束，再继续关闭流程。启动播报不需要页面在线，也不受浏览器自动播放策略影响。

如果 TTS 合成失败或本机播放失败，记录会从 `output=local` 回退为 `output=browser`、标记为未交付，之后由浏览器每秒轮询 `GET /api/announcements` 领取；接口对未交付记录惰性合成（失败按递增间隔重试，最长 120 秒/10 次），成功后返回 `audio_url` 与文本；`GET /api/announcements/{id}/audio` 返回音频，`POST /api/announcements/{id}/ack` 由页面取到音频并尝试播放后确认，退出流程在浏览器回退时会再等待最多 6 秒确认。`POST /api/announcements/preview` 直接用当前 TTS 合成试听并在页面播放，不进入队列。所有 announcement 只存在内存，最多保留 100 条，服务启动时清理遗留的 `announce-*.wav`。

## 串行管线、阶段与持久化

- 运行创建后状态为 `queued`，获取 `_run_lock` 后进入 `running`；每个阶段按 `input` → `asr` → `llm` → `tts` 推进，阶段状态为 `pending`、`running`、`done`、`failed` 或 `skipped`。文本输入的 ASR 为 `skipped`。失败会中止后续阶段，失败被归属到当时阶段（`_StageFailure`）；流式产生的 `partial_reply` 和已产生的文本/音频仍留在运行中。
- 全局锁保证同一时刻只有一个运行执行，即使请求或 KWS 事件同时到达也只是排队。这是单用户本地应用的简化设计，也意味着 TTS 合成慢时会阻塞下一轮。
- TTS 阶段默认使用系统播放：当 `tts_playback=system`、`tts_streaming=true` 且适配器实现 `synth_stream()` 时，`PipelineManager._stream_tts()` 消费原始 PCM 分块，通过 `playback.open_stream_player()` 边收边播（Windows 用 `waveOut`；其它平台依次尝试 `ffplay`/`mpv`/`aplay` 的 stdin 输入），同时累积全部分块并由 `wav_from_pcm()` 写出最终 WAV。系统播放成功时 `run["audio_output"]="system"` 且 `run["tts_streaming"]=true`，前端不再自动播放，仅保留页面手动回放；播放器不可用/失败时 `audio_output="browser"` 并记录 `playback_error`，由浏览器回退。没有 Avatar 就绪时，`tts_streaming=false`、`tts_playback=browser` 或适配器不支持流式时走 `synth()` 完整 WAV；系统模式在 WAV 落盘后交给 `play_wav_file()` 播放。流式合成中途出错时会中止播放器并回退为完整合成。启用 Avatar 且其独立渲染页就绪时，若 `tts_streaming=true`，该阶段改用 `_segmented_avatar_speech()`：优先按句末标点切分，首段合成后立即播放/下发；后续段由后台任务提前合成，与当前段播放并行；每段 `speak` 依次确认，`actions` 只随首段，最终把各段 PCM 合并写入完整 WAV。若关闭 `tts_streaming`，仍只合成一次完整 WAV 后下发一次 `speak`；`tts_playback=browser` 时由 Avatar 逐段播放（`audio_output="avatar"`），`system` 时由主机扬声器播放。首段或后续段合成失败会回退为完整合成并记录 `tts_segment_fallback`。
- 所有运行和阶段转换都通过 `_save_run()` 原子写入 `data/runs/<id>.json`。启动加载时会扫描运行文件，把遗留的 `queued`/`running` 改判为 `failed`（“服务在运行完成前重启”）。取消任务也按同样方式标记失败。
- 输入音频写入 `data/audio/<id>.input.<ext>`（扩展名由文件名或 content-type 确定，支持 WAV/MP3/M4A/WebM/OGG/FLAC 等）；合成结果固定写为 `<id>.output.wav`。`public_run()` 去掉内部 `input.file` 和 `output_file`，API 用 `input` / `output_audio_url` 暴露受控读取入口。ASR 转写后的唤醒词剥离读取配置顶层 `wake_words`，不再读取 `wake.options.wake_words`。
- 裁剪按 `retain_runs` 进行：优先删除最旧的终态（`succeeded`/`failed`）运行及其 JSON 和音频；没有终态可删时停止。裁剪发生在启动、每次运行结束和热切换配置后。`summary()` 按总运行、活动运行、成功、失败统计。
- 运行记录没有数据库或索引，启动时读取全部 JSON 到内存，API 列表按 `created_at` 倒序；适合单用户、数百条以内的本地记录。

## 安全模型

- `SOULMATE_ACCESS_TOKEN` 在 `create_app()` 时读取，空值表示关闭。中间件检查路径以 `/api` 开头且不属于 `/api/health`、`/api/docs`、`/api/openapi.json` 的请求，读取 `X-SoulMate-Token` 并用 `hmac.compare_digest` 与令牌比较；失败返回 401 JSON。`/api` 响应加 `Cache-Control: no-store`。
- 令牌保护的是 API，不保护 `/`、`/index.html`、`/static/*` 等静态资源；面板能在没有令牌时加载，但随后会因 401 弹窗并向浏览器 localStorage 写入用户输入的令牌。不存在账号、角色或会话 Cookie；所有客户端共享一个令牌。
- 默认监听 `127.0.0.1`，适合只在本机使用。内置服务没有 TLS，跨机访问需由调用方或反向代理提供加密；共享令牌模式不等同于多用户权限隔离。
- `data/config.json` 保存下游 API Key，写入后尝试设置 0600（在 Windows 上权限语义有限）；公共 API 只返回脱敏预览。运行记录含用户文本、回复、用量和录音元数据，需按敏感数据保护。

## 新增一个适配器

1. 在对应的 `adapters/<role>.py` 定义 `BaseAdapter` 子类，声明 `role`、`kind`、`label`、`description`、`default_base_url`、`supports_remote`（唤醒还要 `supports_watch`）。`option_fields()` 返回的 `OptionField` 同时驱动配置默认值、校验和面板表单。
2. 实现该角色在管线中的方法（`transcribe`、`chat`、`synth`，或 `baseline_cursor`/`poll`），以及不会抛异常的 `health()`（通常用 `self._get_json()` 探测，再用 `self._health()` 构造结果）；TTS 适配器可选实现 `synth_stream()` 以支持系统流式播放；需要远端面板时实现 `remote_state()`，需要动作/设置时实现 `remote_action()`/`remote_update()`。下游错误统一转换为 `AdapterError`，HTTP 细节优先复用 `self._request()`、`self._get_json()`、`self._get_bytes()` 和 `self._timeout()`。
3. 在 `adapters/__init__.py` 的 `KINDS[role][kind]` 中注册类，并添加用假适配器替换 `manager._adapters` 的单元测试；`/api/adapters` 和配置校验会立即识别新类。更新 `ROLE_META` 只影响默认 kind，对新 kind 非必需；新角色的增加还需要扩展管线阶段与 UI，不在本节的范围内。

下面的 TTS 扩展示例把接口改为 `/api/synthesize`，并新增 speaker 选项：

```python
from .base import AdapterError, BaseAdapter, OptionField, TTSResult

class PiperTTSAdapter(BaseAdapter):
    role = "tts"
    kind = "piper"
    label = "Piper HTTP TTS"
    description = "Local Piper synthesis service returning WAV."
    default_base_url = "http://127.0.0.1:50050"

    @classmethod
    def option_fields(cls):
        return [
            OptionField("speaker", "Speaker", "text", "default"),
            OptionField("timeout_seconds", "Timeout (s)", "number", 60.0, min=5.0, max=300.0),
        ]

    async def synth(self, text: str) -> TTSResult:
        response = await self._request(
            "POST", "/api/synthesize",
            json={"text": text, "speaker": self.options.get("speaker")},
            timeout=self._timeout(60.0),
        )
        if not response.content.startswith(b"RIFF"):
            raise AdapterError("Piper did not return WAV audio")
        return TTSResult(audio=response.content)

# adapters/__init__.py: KINDS["tts"]["piper"] = PiperTTSAdapter
```

## 新协议与扩展实例

- **同协议、新服务**：绝大多数本地服务都提供 JSON/二进制 HTTP。像上面的 TTS 适配器一样实现角色方法即可，不需要改管线。如果协议只是认证方式或端点路径不同，继承已有适配器（如 `OpenAIASRAdapter`）并覆盖选项、base URL 和端点路径通常更省事。
- **新增轮询型唤醒源**：实现 `supports_watch = True` 以及返回 `PollResult` 的 `baseline_cursor()`/`poll()`；适配器负责把上游事件转换成 `WakeRecording`。非轮询来源（例如直接推送 Webhook）不能只靠现有监听器，需要新增一个经由 API 鉴权中间件的路由，在回调时调用 `manager.submit_audio(...)`。
- **流式/二进制协议**：把解码和校验放在适配器内部，向上仍返回 `ASRResult`、`LLMResult` 或 `TTSResult`。若需要自定义连接而非 `httpx.AsyncClient`，覆盖 `client()` 相关用法并在 `aclose()` 中释放资源；保留 `AdapterError` 和 `health()` 永不抛异常的约定。
- **新增角色**（不是新 kind）需要同时改 `ROLE_ORDER`、`ROLE_META`、KINDS、管线阶段、配置和面板，并考虑运行记录字段；当前设计把五个角色（`wake`、`asr`、`llm`、`tts`、`avatar`）视为固定骨架。

## 已知边界

运行队列全局串行；不保存 KWS 游标，重启/热切换不补播旧事件；没有运行恢复或断点续跑；没有内置 TLS、账号或 RBAC；TTS 流式播放依赖主机系统音频输出：Windows 使用 `waveOut` 流式 PCM，其它平台需要 `ffplay`/`mpv`/`aplay` 之一，缺失或没有音频设备时回退浏览器；流式中途失败会回退完整合成，可能从头重播已播出的部分；没有 Avatar 就绪时 `tts_playback=browser` 仍使用完整 WAV 而非浏览器内流式播放。Avatar 的展示只存在于独立的浏览器渲染页：`--open` 启动时会在 Avatar 健康后自动打开该页，但受系统浏览器启动影响，未打开页面或被关闭时，入队指令按其 TTL 等待（`enter` 长期保留，`speak` 30 秒、`leave` 60 秒后过期），启动/退出语句会回退到主机播报；Avatar 本身接收按句切分的完整 WAV 段（非 PCM 流式），每段一次 `speak` 确认往返，判句来自标点而非语义，且要求浏览器允许播放；多个渲染页同时在线时由 Avatar 内核选择主客户端（内嵌 embed 页面优先）。配置热应用前先把新配置写入磁盘；本地项目可单模块或一键拉起，也可按配置端口和命令行特征关闭进程，但没有常驻监控、自动重启或跨主机进程管理，KWS / ASR / CosyVoice 的启动依赖 PowerShell，CosyVoice 启动器固定监听 `0.0.0.0`。条件播报只保存在进程内存中；主路径依赖运行 SoulMate 的主机有可用音频输出，缺失时回退到页面轮询与浏览器自动播放权限；唤醒词同步依赖本地 KWS 项目文件和 PowerShell 生成脚本，不管理 KWS 的其它关键词格式（增强分数、单关键词阈值）。完整重启 KWS 服务会按端口和 `kws.server` 命令行匹配进程，非本机地址或无法确认进程时只写文件并给出提示，不会贸然结束其它服务。以上取舍使单用户本地部署保持简单，也意味着它不是多租户或高并发服务。
