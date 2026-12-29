# 小奶鸟语音助手 · macOS

桌面上常驻的是原来的 Rust 奶鸟。没有常驻聊天面板，没有语音播放。点击小鸟开始听，再次点击结束。回复显示在小鸟上方的原生毛玻璃气泡里，最多 20 个字，约 3 秒后消失。右键菜单可打字、体验预约或取消当前任务。示例模式和麦克风输入都经过本地语音识别和真实 Qwen 模型。

## 启动

在 MilkBirdClient 根目录运行：

```sh
./apps/voice/run.sh
```

- 在 Apple Silicon Mac 上使用。开发环境为 macOS 15、Xcode 命令行工具、Rust 1.90+ 和 Python 3.11。默认在 MilkBirdClient 同级目录查找 booking-assistant（联调版本 de2dedd）。其他路径可通过 `BOOKING_ROOT=/path/to/booking-assistant ./apps/voice/run.sh` 指定。
- 首次运行下载约 134 MB 的 X-ASR 模型包、约 968 MB 的 Qwen3 4 位权重、分词器和依赖。演示用的 4 条中文输入由系统 Tingting 语音在构建时直接写入文件，不会播放。语音与文本推理离线运行，无需 API Key。
- 再次打开可用 `open apps/voice/.build/MilkBirdVoice.app`。这是依赖当前工作区的开发包，不能单独分发。退出时右键选择「退出桌宠」。
- 第一次点击奶鸟会请求麦克风权限。看到「我在听」后直接说话。聆听状态有额头上方的波纹提示，连续 45 秒没有识别到语音会关麦。锁屏、系统休眠和隐身时也会结束聆听。若未授权，可右键「打字给奶鸟…」。
- 不开麦体验时，右键选择「体验语音预约」，或退出后运行 `./apps/voice/run.sh --demo`。示例音频只作为识别输入，气泡会短暂展示听到的文字。

## 试一遍

说「帮我订个会议室」，再补充「明天下午三点，六个人」「一个小时，项目周会」。奶鸟会弹出独立确认窗。开口说「等一下，改到四点」，会撤销旧确认并生成新卡片。也可说「换一间」或「算了」。说「确认」不能触发提交，必须亲自点确认。点击确认后关闭麦克风，按预约助手的实际回执显示结果。

默认使用**模拟房源**。会议室开放时间为北京时间 08:00–23:00，30 分钟粒度。模拟订单只存在本次运行中，不改动个人真实预约。没有真实学校登录时，不会静默切换到实约。

如要联调学校系统，先自行登录 booking-assistant，再退出当前实例，运行 `./apps/voice/run.sh --live`。此时查询会访问学校接口，确认窗口标记为「校园实约」，**点击「确认预约」会真实下单**。实约模式禁用语音示例。真实校园账号尚未联调。若提交结果未知，应先查询学校系统，避免重复提交。

## 架构与边界

1. `apps/pet` 负责 AppKit 主事件循环、透明桌宠、原有动作、拖动、菜单和短气泡。`voice-host` 是单独的构建特性，普通桌宠不加载 Python 和语音模块。
2. `Assistant.swift` 协调麦克风和会话。`Audio.swift` 通过子进程管道发送内存中的音频，不保存麦克风录音，不开放 HTTP 端口。`Popup.swift` 只在确认或主动打字时创建临时窗口。
3. `speech.py` 运行 [X-ASR](https://github.com/Gilgamesh-J/X-ASR) 的 160 ms 流式模型。`worker.py` 在独立线程调度推理。语音片段触发打断，递增轮次并使之前的回复、查询与确认失效。已提交的预约不能靠打断撤销。
4. `brain.py` 用 MLX 在本机运行 [Qwen3-1.7B-4bit](https://huggingface.co/mlx-community/Qwen3-1.7B-4bit)。模型负责闲聊、识别预约意图和提取字段。保留最近三轮短对话。模型在首次使用时加载，空闲约两分钟后释放权重。`dialogue.py` 对日期、时间和人数进行校验，并为缺失字段生成短问题。模型不能取得登录凭据或直接执行提交。
5. `booking.py` 使用 booking-assistant 的房源扫描、`free_slots`、`reserve_room` 和 `Confirmation`。默认仅替换学校 HTTP 和本地记账。每次生成独立确认编号，超时、换房或改口后旧编号无效。确认按钮只消费当前预览一次。

## 验证

在 `apps/voice` 运行：

```sh
./run.sh --build
HF_HUB_OFFLINE=1 .build/env/bin/python -m unittest -v
cargo test --locked --features voice-host --manifest-path ../pet/Cargo.toml
```

状态测试注入预约意图以隔离并发与回执行为。集成测试使用真实本地模型和 48 kHz 合成音频，验证多轮补充、临时改口及非预约问答。没有用真实账号下单。语音识别、中文日期解析和小模型仍可能出错，请在弹窗中核对日期、人数、时段和标题。
