# xiaozhi-esp32 · feature/persistent-connection

基于 [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) v2.2.2，针对 **M5Stack AtomS3R + Echo Base** 的持续连接与服务端主动推送扩展。

## 主要改动

### 1. 持续 WebSocket 连接
原版固件每次对话结束后会断开 WebSocket，下次唤醒需重新握手（约 1s 延迟）。本分支改为：
- 设备激活完成后自动建立 WebSocket 并**保持常驻**
- 对话结束后连接不断开，直接进入待机
- 服务端断连后 **5s 自动重连**，失败则 10s 后重试

### 2. 保活 Ping
每 **30 秒**向服务端发送 `{"type":"ping"}`，无论设备处于何种状态（Idle / Listening / Speaking），确保连接不被服务端超时（120s）踢掉。

### 3. 服务端主动推送语音
服务端可在任意时刻主动向设备推送语音，无需用户先唤醒：

**固件接收逻辑：**
- 收到 `{"type":"speak","text":"..."}` 消息 → 切换到 Speaking 状态并显示文字
- 音频包到达 Idle 状态时自动触发播放（兼容服务端直接推音频的场景）
- 播放结束（`tts stop`）后回到 **Idle**（不进入 Listening）
- 设备正在对话或聆听时，推送音频被丢弃（保护当前对话）

**服务端配合：**
```
POST /xiaozhi/push
{"device_id": "xx:xx:xx:xx:xx:xx", "text": "你有一条新消息"}
```

### 4. 智能状态区分
通过 `user_initiated_conversation_` 标志区分「用户主动发起的对话」和「服务端推送」：
- 用户唤醒 → 对话 → AI 回复完毕 → 回到 **Listening**（等待继续）
- 服务端推送 → 播放完毕 → 回到 **Idle**（待机）

## 硬件配置

| 项目 | 参数 |
|------|------|
| 主控 | ESP32-S3-PICO-1 (LGA56) |
| Flash | 8MB |
| PSRAM | 8MB (AP_3v3) |
| 音频 Codec | ES8311（Echo Base 扩展） |
| 唤醒词 | 你好小智 (WakeNet9) |
| OTA 地址 | `https://demo2.zkid.xyz/xiaozhi/ota/` |

## 编译环境

```bash
# ESP-IDF v5.5.2+
cd ~/Documents/esp/esp-idf && . ./export.sh

# 编译
idf.py build

# 刷入
idf.py -p /dev/cu.usbmodem1101 flash
```

## 协议说明

固件新增处理的消息类型：

| 消息 | 方向 | 说明 |
|------|------|------|
| `{"type":"speak","text":"..."}` | 服务端→设备 | 服务端主动推送，设备切换到 Speaking 状态 |
| `{"type":"ping"}` | 设备→服务端 | 每 30s 发送，保持连接活跃 |

## 改动文件

| 文件 | 改动说明 |
|------|---------|
| `main/application.cc` | 持续连接、推送处理、ping 计时器、状态机修复 |
| `main/application.h` | 新增事件位、成员变量声明 |
| `main/protocols/protocol.cc` | 新增 `SendPing()` |
| `main/protocols/protocol.h` | 新增 `SendPing()` 声明 |
| `main/protocols/websocket_protocol.cc` | 新增收发日志 |
| `tools/test_client.py` | Python 模拟客户端，用于调试推送链路 |

## 服务端需要的改动

详见 [服务端改动说明](#服务端改动说明)。

核心：用 `device_id` 维护连接表，提供 HTTP 接口触发推送，推送前发送 `{"type":"tts","state":"start"}` + 音频帧 + `{"type":"tts","state":"stop"}`。
