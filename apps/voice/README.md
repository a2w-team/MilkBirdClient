# 小奶鸟 · macOS 语音预约演示

在 MilkBirdClient 的根目录运行 `./apps/voice/run.sh`。首次运行需要联网下载依赖和约 134 MB 的中英文识别模型。应用在本机识别语音、解析预约信息并使用系统中文语音朗读。没有接入通用聊天模型。桌宠帧来自 `apps/pet` 的 Rust 渲染器。此演示是独立原生浮窗，不依赖托盘进程。

## 环境和启动

- 在 Apple Silicon、macOS 15、Swift 6.2 和 Python 3.11 上验证。需安装 Xcode 命令行工具、Rust 1.90+、Python 3.11+ 和系统中文语音 Tingting。
- 默认在 MilkBirdClient 的同级目录查找 `booking-assistant`。其他位置用 `BOOKING_ROOT=/path/to/booking-assistant ./apps/voice/run.sh`。
- 默认使用**模拟房源**。语音示例和麦克风输入不会提交真实预约。直接运行 `./apps/voice/run.sh --demo` 可启动后自动播放示例。已有实例时先点 × 退出。
- 再次启动可以用 `open apps/voice/.build/MilkBirdVoice.app`。构建产物依赖当前工作区里的 Python 环境、模型和源码，不能单独拷贝应用包运行。

## 试一遍

点「语音示例」，四段系统合成中文音频会送入与麦克风相同的识别管道，界面显示识别文字。第四句会打断奶鸟的回复并更新待确认预约。示例不需要麦克风权限。

点「通话」或小鸟并允许麦克风，等「麦克风已开启」后开始说话。也可以直接打字，回车发送。建议示例：

1. 帮我订个会议室。
2. 明天下午三点，六个人。
3. 一个小时，项目周会。
4. 等一下，改到四点。
5. 换一间。

随时开口、点击停止按钮或在窗口获得焦点时按 Esc 可以打断。说「算了」丢弃草稿。说「确认」不会下单，只有点卡片的确认按钮才调用提交。点击「结束」关闭麦克风，右上角扬声器开关可静音。嘈杂环境或外放回声可能引起误触发，可用耳机或关闭朗读。30 分钟粒度的模拟会议室开放时间为北京时间 08:00–23:00。演示预约只在当前进程有效。

## 预约边界

`booking.py` 在独立 Python 子进程导入 booking-assistant 的 `assistant.daemon`。使用指定日期的房源查询、`free_slots`、`reserve_room` 及其 `Confirmation`，由原生卡片接管确认界面。默认只替换学校 HTTP 调用和本地记账，不启动认证守护、不写真实预约库。确认单一次有效，沿用预约助手的超时；改口或取消会作废旧卡片。提交结果未知时请先查看学校系统，不自动重试。

仅在已自行登录 booking-assistant 且确实需要真实预约时，退出模拟实例后用 `./apps/voice/run.sh --live`。此时会访问学校接口，**点「确认预约」会实际提交**，不提供自动示例。当前未完成真实校园账号联调，依赖上游接口和本地登录状态。

## 本地验证

在 `apps/voice` 运行：

```sh
./run.sh --build
.build/env/bin/python -m unittest -v
```

识别引擎使用 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 和 [X-ASR](https://github.com/Gilgamesh-J/X-ASR) 的 160 ms 流式量化模型。下载地址和校验值见 run.sh。语音仅通过本机进程管道传输，不保存麦克风音频。构建时生成的四段示例音频、模型、虚拟环境和应用包均由 Git 忽略。
