# 奶鸟语音助手 · macOS

单击奶鸟开麦，看到「在听」就可以说话。停顿后自动发送，再单击关麦。双击可以打字。回复跟随桌宠显示，长问题和房间建议会自动换行。

试试分几次说「帮我约个会议室」「明天下午三点，六个人」「E1 五楼，开一小时，项目周会」。你可以打断奶鸟，再补一句「改到四点」。奶鸟会带着之前的条件重新查房。改口后，旧卡不能再提交。只有点击当前预约卡上的确认按钮才会提交。点「取消」或在右键菜单里取消任务会清空当前对话。

## 本机启动

在 Apple Silicon Mac 上使用。开发环境为 macOS 15、Xcode 命令行工具、Rust 1.90+ 和 Python 3.11。默认使用仓库同级目录的 booking-assistant，其他位置可在构建时指定 BOOKING_ROOT。

在 MilkBirdClient 项目根目录运行以下命令。第一条也可在 Finder 里双击执行。Key 可以稍后配置，未配置时会提示，下一轮会话会重新读取。

```sh
./apps/voice/configure-deepseek.command
./apps/voice/run.sh
```

- 配置程序隐藏输入，把 Key 写入本机 `~/.config/milkbird/deepseek.env`，权限 600。请勿将文件提交到仓库。工作进程环境变量 `DEEPSEEK_API_KEY` 优先。默认使用 [deepseek-flash](https://api-docs.deepseek.com/quick_start/pricing/)，关闭思考模式。要自行指定 `DEEPSEEK_MODEL` 等运行环境变量，可在构建后从终端直接启动 `apps/voice/.build/MilkBirdVoice.app/Contents/MacOS/MilkBirdVoice`。
- 首次构建会下载 Python 依赖、Silero VAD 和备用 X-ASR 权重。已有开发包可以直接打开 `apps/voice/.build/MilkBirdVoice.app`。它依赖本机工作区，无法独立分发。
- 默认使用模拟校园房源。右键「体验语音预约」用预生成的四段中文语音走完整链路。**配置 Key 后，即使使用模拟房源也会调用 DeepSeek API，可能产生费用。** 原始语音在本机处理。定稿文字、近期对话、预约条件和候选房间摘要会发送给 DeepSeek。学校凭据、内部房间键和确认编号留在本地。
- 真实校园联调需要先登录 booking-assistant，退出正在运行的奶鸟，再执行 `./apps/voice/run.sh --live`。开口提及预约就可能触发只读预查。**「校园实约」卡上的确认按钮会真实下单。** 提交结果未知时，请先到学校系统核实。实约模式禁用示例。

## 交互流程

1. 本机优先使用 SenseVoice CoreML，每积累约 512 毫秒语音重新识别一次，句末定稿。构建时从 WristMemo 工程读取模型和 Swift 实现，可以用 `MILKBIRD_SENSE_ROOT` 指定工程位置。缺少模型时用 X-ASR。
2. MacJev 在本机判断临时字幕是否涉及会议室，只能触发读操作。默认从仓库同级的 `milkbird-stream-eval-zh-v1/bench/models/MacJev-322M-4K-Laya-MLX` 加载，也可通过 `MILKBIRD_MACJEV_DIR` 指定带推理代码的模型目录。缺少它时等待 DeepSeek 判断话题。
3. 查房与 DeepSeek 理解本轮消息并行进行。没有指定日期时，先看北京时间今天剩余的时段，今天没有匹配再看明天。未提供时长时用半小时查候选。预查结果不会自动填成用户选择。地点、时间等条件改变时，按新条件重新筛选。
4. 对预约请求，第二次 DeepSeek 调用结合本轮消息、近期对话、已知条件、上次候选与最新空房，决定追问、建议或生成预览。没有固定追问顺序，也没有关键词解析兜底。服务失败会提示重试。新一轮输入会使迟到的旧回复失效。
5. 本机校验字段类型、必要条件与候选编号。日期、开始时间、时长、人数、主题齐全且有匹配时段，预约助手才可生成确认卡。房间详情在出卡前重新检查，发生冲突会把更新后的候选交给模型。点击提交时再次核对卡片、有效期与账号。语音和模型均无提交权限。

## 验证

在 `apps/voice` 目录运行以下命令。

```sh
./run.sh --build
HF_HUB_OFFLINE=1 .build/env/bin/python -B -m unittest -v
swiftc VoiceGate.swift tests/VoiceGateTests.swift -o .build/gate-tests && .build/gate-tests
cargo test --locked --features voice-host --manifest-path ../pet/Cargo.toml
```

`test_concierge.py` 以模拟的 DeepSeek 回复和学校 HTTP 接口验证新流程，使用真实预约助手代码。有 MacJev 权重时也跑语音预查。旧版离线对话仅用于 `test_voice.py` 回归测试，缺少旧 Qwen 权重时跳过对应集成测试。自动测试不调用付费模型或校园预约服务。
