# xiaozhi-esp32-server — feature/persistent-connection

基于 [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) 的扩展分支，针对 **M5Stack AtomS3R + Echo Base** 硬件，实现服务端主动向设备推送语音的能力。

---

## 新增功能

### 1. 设备连接注册表

`WebSocketServer` 维护一张 `active_connections` 字典，设备连接时自动注册、断线时自动注销：

```python
active_connections: dict[str, ConnectionHandler]
# key = device_id (MAC地址), value = ConnectionHandler 实例
```

### 2. 服务端主动推送语音接口

```
POST /xiaozhi/push
Content-Type: application/json

{
  "device_id": "98:88:e0:0e:eb:ec",
  "text": "你有一条新消息，请注意查收"
}
```

**响应示例：**

```json
// 成功
{"success": true, "device_id": "98:88:e0:0e:eb:ec", "text": "你有一条新消息"}

// 设备不在线
{"error": "device not connected", "device_id": "98:88:e0:0e:eb:ec"}
```

推送流程：
1. 查连接表，找到设备对应的 `ConnectionHandler`
2. 发送 `{"type":"tts","state":"start"}` 让固件切换到播放状态
3. 调用现有 TTS 流程（阿里云 CosyVoice 流式）生成并发送音频
4. TTS 完成后自动发送 `{"type":"tts","state":"stop"}`

### 3. Ping 保活修复

设备每 30 秒发送一次 ping，服务端收到后刷新 `last_activity_time`，避免被 `close_connection_no_voice_time` 超时踢掉。

---

## 改动文件

| 文件 | 改动说明 |
|------|----------|
| `core/websocket_server.py` | 新增 `active_connections` 字典及 `register/unregister` 方法 |
| `core/connection.py` | 连接时注册、断线时注销；新增 `speak_text()` 方法 |
| `core/http_server.py` | 新增 `POST /xiaozhi/push` 路由及处理逻辑 |
| `core/handle/textHandler/pingMessageHandler.py` | ping 始终刷新活跃时间，与 pong 开关解耦 |
| `app.py` | 将 `ws_server` 传入 `SimpleHttpServer` 以共享连接表 |
| `requirements-minimal.txt` | 去除 torch/funasr，精简依赖（配合 Groq ASR + DeepSeek LLM）|

---

## 部署配置（最小化，无 torch）

```yaml
# data/.config.yaml
selected_module:
  VAD: SileroVAD
  ASR: GroqASR          # Groq Whisper，免费
  LLM: DeepSeekLLM      # DeepSeek API
  TTS: AliBLTTS         # 阿里云 CosyVoice 流式
  Memory: nomem
  Intent: function_call

ASR:
  GroqASR:
    type: openai
    api_key: <your_groq_key>
    base_url: https://api.groq.com/openai/v1/audio/transcriptions
    model_name: whisper-large-v3-turbo
    output_dir: tmp/

LLM:
  DeepSeekLLM:
    type: openai
    base_url: https://api.deepseek.com/v1
    model_name: deepseek-chat
    api_key: <your_deepseek_key>

TTS:
  AliBLTTS:
    type: alibl_stream
    api_key: <your_aliyun_key>
    model: cosyvoice-v2
    voice: longcheng_v2
    output_dir: tmp/
```

系统依赖：
```bash
apt install libopus0 ffmpeg
pip install -r requirements-minimal.txt
```

---

## 已知局限

- Push 无队列：设备断线窗口期间的推送会丢失（`success:true` 为乐观响应）
- 无重试机制
- 跨会话无记忆（`nomem` 模式），断线重连后上下文清空
- 服务器在 GCP 新加坡，音频流跨境略有抖动，建议迁移至国内云

---

## 固件配合

配合使用 `feature/persistent-connection` 分支的固件（AtomS3R + Echo Base）：
- 设备在 Idle 状态时不主动关闭 WebSocket
- 支持处理服务端下发的 `tts/start` + 音频帧
- 每 30 秒发送 ping 保活
