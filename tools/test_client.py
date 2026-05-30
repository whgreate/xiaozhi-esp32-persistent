#!/usr/bin/env python3
"""
小智 ESP32 模拟客户端
模拟设备行为：OTA 握手 → WebSocket 连接 → 发送麦克风音频 → 接收 TTS 播放
用法:
  python3 test_client.py                  # 交互模式（麦克风录音 + 扬声器播放）
  python3 test_client.py --file audio.wav # 发送 WAV 文件
  python3 test_client.py --text "你好"    # 文本直接输入（跳过 ASR）
  python3 test_client.py --ota-only       # 只测试 OTA 接口
"""

import asyncio
import json
import uuid
import struct
import time
import argparse
import sys
import threading
import queue
import numpy as np
import requests
import websockets
import opuslib
import sounddevice as sd

# ── 设备参数（模拟 AtomS3R）──────────────────────────────
OTA_URL       = "https://demo2.zkid.xyz/xiaozhi/ota/"
DEVICE_ID     = "98:88:e0:0e:eb:ec"   # AtomS3R MAC
CLIENT_ID     = str(uuid.uuid4())
DEVICE_MODEL  = "atoms3r-echo-base"
FW_VERSION    = "2.2.2"

# ── 音频参数 ─────────────────────────────────────────────
SAMPLE_RATE   = 16000   # 上行采样率（发往服务端）
FRAME_MS      = 60      # 帧长 ms
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000   # 960 samples
CHANNELS      = 1

# ── 颜色输出 ─────────────────────────────────────────────
def c(color, text):
    codes = {"red": 31, "green": 32, "yellow": 33, "cyan": 36, "gray": 90}
    return f"\033[{codes.get(color,0)}m{text}\033[0m"

def log(tag, msg, color="gray"):
    print(f"{c(color, f'[{tag}]')} {msg}")


# ════════════════════════════════════════════════════════
# 1. OTA 握手
# ════════════════════════════════════════════════════════
def ota_handshake(ota_url: str) -> dict:
    log("OTA", f"POST {ota_url}", "cyan")
    headers = {
        "Device-Id":      DEVICE_ID,
        "Client-Id":      CLIENT_ID,
        "device-model":   DEVICE_MODEL,
        "device-version": FW_VERSION,
        "User-Agent":     f"{DEVICE_MODEL}/{FW_VERSION}",
    }
    body = {
        "version": 2,
        "mac_address": DEVICE_ID,
        "uuid": CLIENT_ID,
        "chip_model_name": "esp32s3",
        "application": {"name": "xiaozhi", "version": FW_VERSION},
    }
    r = requests.post(ota_url, json=body, headers=headers, timeout=10)
    r.raise_for_status()
    data = r.json()
    log("OTA", json.dumps(data, ensure_ascii=False, indent=2), "green")
    return data


# ════════════════════════════════════════════════════════
# 2. 主客户端
# ════════════════════════════════════════════════════════
class XiaozhiClient:
    def __init__(self, ws_url: str, token: str | None):
        self.ws_url   = ws_url
        self.token    = token
        self.ws       = None
        self.session_id    = None
        self.server_rate   = 24000   # 服务端下行采样率（hello 后更新）
        self.server_frame_ms = 60

        # Opus 编解码器
        self.encoder = opuslib.Encoder(SAMPLE_RATE, CHANNELS, opuslib.APPLICATION_VOIP)
        # 解码器在收到 server hello 后按服务端采样率初始化
        self.decoder = None

        # 音频播放队列（持续流）
        self._audio_queue   = queue.Queue(maxsize=100)
        self._stream        = None
        self._stream_thread = None

    # ── 连接 ────────────────────────────────────────────
    async def connect(self):
        headers = {
            "Device-Id": DEVICE_ID,
            "Client-Id": CLIENT_ID,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        log("WS", f"连接 {self.ws_url}", "cyan")
        self.ws = await websockets.connect(
            self.ws_url,
            additional_headers=headers,
            open_timeout=10,
        )
        log("WS", "已连接", "green")

    # ── 发送 hello ──────────────────────────────────────
    async def send_hello(self):
        msg = {
            "type": "hello",
            "version": 1,
            "transport": "websocket",
            "features": {"aec": True, "mcp": True},
            "audio_params": {
                "format": "opus",
                "sample_rate": SAMPLE_RATE,
                "channels": CHANNELS,
                "frame_duration": FRAME_MS,
            },
        }
        await self.ws.send(json.dumps(msg))
        log("TX", f"hello → {msg}", "yellow")

    # ── 等待 server hello ───────────────────────────────
    async def wait_server_hello(self):
        async for raw in self.ws:
            if isinstance(raw, bytes):
                continue
            data = json.loads(raw)
            if data.get("type") == "hello":
                self.session_id = data.get("session_id", "")
                ap = data.get("audio_params", {})
                self.server_rate     = ap.get("sample_rate", 24000)
                self.server_frame_ms = ap.get("frame_duration", 60)
                self.decoder = opuslib.Decoder(self.server_rate, CHANNELS)
                log("RX", f"server hello  session={self.session_id}  "
                          f"down_rate={self.server_rate}Hz  frame={self.server_frame_ms}ms", "green")
                return
            log("RX", f"(before hello) {data}", "gray")

    # ── 发送 listen start ───────────────────────────────
    async def send_listen_start(self, mode="auto"):
        msg = {"type": "listen", "state": "start", "mode": mode}
        await self.ws.send(json.dumps(msg))
        log("TX", f"listen start (mode={mode})", "yellow")

    # ── 发送 listen stop ────────────────────────────────
    async def send_listen_stop(self):
        msg = {"type": "listen", "state": "stop"}
        await self.ws.send(json.dumps(msg))
        log("TX", "listen stop", "yellow")

    # ── 发送文本（跳过 ASR）──────────────────────────────
    async def send_text(self, text: str):
        msg = {"type": "listen", "state": "detect", "text": text, "mode": "auto"}
        await self.ws.send(json.dumps(msg))
        log("TX", f"detect text → {text}", "yellow")

    # ── 发送 abort ──────────────────────────────────────
    async def send_abort(self):
        msg = {"type": "abort", "session_id": self.session_id}
        await self.ws.send(json.dumps(msg))
        log("TX", "abort", "yellow")

    # ── 编码并发送一帧 PCM ──────────────────────────────
    async def send_pcm_frame(self, pcm: np.ndarray):
        pcm16 = (pcm * 32767).astype(np.int16)
        # 若帧不足则补零
        if len(pcm16) < FRAME_SAMPLES:
            pcm16 = np.pad(pcm16, (0, FRAME_SAMPLES - len(pcm16)))
        opus = self.encoder.encode(pcm16.tobytes(), FRAME_SAMPLES)
        await self.ws.send(bytes(opus))

    # ── 接收消息循环 ─────────────────────────────────────
    async def recv_loop(self, stop_event: asyncio.Event):
        try:
            async for raw in self.ws:
                if stop_event.is_set():
                    break
                if isinstance(raw, bytes):
                    self._on_audio(raw)
                else:
                    self._on_json(json.loads(raw), stop_event)
        except websockets.exceptions.ConnectionClosed as e:
            log("WS", f"连接关闭: {e}", "red")
            stop_event.set()

    def _on_json(self, data: dict, stop_event: asyncio.Event):
        t = data.get("type", "?")
        if t == "tts":
            state = data.get("state", "")
            text  = data.get("text", "")
            if state == "sentence_start":
                log("RX", f"TTS ▶ {text}", "cyan")
            elif state == "stop":
                log("RX", "TTS 结束", "cyan")
                stop_event.set()
        elif t == "stt":
            log("RX", f"STT ◀ {data.get('text','')}", "green")
        elif t == "goodbye":
            log("RX", "goodbye", "red")
            stop_event.set()
        elif t == "pong":
            pass
        else:
            log("RX", json.dumps(data, ensure_ascii=False), "gray")

    def _ensure_stream(self):
        if self._stream is not None:
            return
        self._stream = sd.OutputStream(
            samplerate=self.server_rate,
            channels=CHANNELS,
            dtype='float32',
            blocksize=self.server_rate * self.server_frame_ms // 1000,
        )
        self._stream.start()
        self._stream_thread = threading.Thread(target=self._play_thread, daemon=True)
        self._stream_thread.start()

    def _on_audio(self, data: bytes):
        if not self.decoder:
            return
        try:
            frame_samples = self.server_rate * self.server_frame_ms // 1000
            pcm = self.decoder.decode(data, frame_samples)
            arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            self._ensure_stream()
            self._audio_queue.put(arr, timeout=1)
        except Exception as e:
            log("AUDIO", f"解码失败: {e}", "red")

    def _play_thread(self):
        stream = self._stream  # 保持本地引用，避免 close() 后变 None
        frame_samples = self.server_rate * self.server_frame_ms // 1000
        silence = np.zeros(frame_samples, dtype=np.float32)
        while stream and stream.active:
            try:
                arr = self._audio_queue.get(timeout=0.5)
                stream.write(arr)
            except queue.Empty:
                stream.write(silence)

    async def close(self):
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        if self.ws:
            await self.ws.close()


# ════════════════════════════════════════════════════════
# 3. 交互模式（麦克风录音）
# ════════════════════════════════════════════════════════
async def run_mic(client: XiaozhiClient):
    print(c("cyan", "\n按 Enter 开始录音，再按 Enter 停止并发送，Ctrl+C 退出\n"))
    while True:
        input(">>> 按 Enter 开始说话...")
        await client.send_listen_start(mode="manual")

        frames = []
        recording = True

        def callback(indata, frame_count, time_info, status):
            if recording:
                frames.append(indata.copy())

        stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=CHANNELS,
                                dtype='float32', blocksize=FRAME_SAMPLES,
                                callback=callback)
        stream.start()
        input(">>> 说话中... 按 Enter 停止")
        recording = False
        stream.stop()
        stream.close()

        log("MIC", f"录制了 {len(frames)} 帧 ({len(frames)*FRAME_MS}ms)", "yellow")

        for frame in frames:
            await client.send_pcm_frame(frame.flatten())

        await client.send_listen_stop()

        stop_evt = asyncio.Event()
        await asyncio.wait_for(client.recv_loop(stop_evt), timeout=30)


# ════════════════════════════════════════════════════════
# 4. WAV 文件模式
# ════════════════════════════════════════════════════════
async def run_wav(client: XiaozhiClient, wav_path: str):
    import wave
    log("WAV", f"发送文件: {wav_path}", "cyan")
    with wave.open(wav_path, 'rb') as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())

    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch == 2:
        pcm = pcm[::2]  # 取左声道

    # 重采样到 16kHz
    if sr != SAMPLE_RATE:
        ratio = SAMPLE_RATE / sr
        new_len = int(len(pcm) * ratio)
        pcm = np.interp(np.linspace(0, len(pcm)-1, new_len),
                        np.arange(len(pcm)), pcm)

    await client.send_listen_start(mode="manual")
    for i in range(0, len(pcm), FRAME_SAMPLES):
        frame = pcm[i:i+FRAME_SAMPLES]
        await client.send_pcm_frame(frame)
        await asyncio.sleep(FRAME_MS / 1000 * 0.5)  # 半速发送，不要撑爆缓冲

    await client.send_listen_stop()
    log("WAV", "发送完毕，等待回复...", "yellow")

    stop_evt = asyncio.Event()
    try:
        await asyncio.wait_for(client.recv_loop(stop_evt), timeout=30)
    except asyncio.TimeoutError:
        log("WAV", "等待超时", "red")


# ════════════════════════════════════════════════════════
# 5. 文本模式
# ════════════════════════════════════════════════════════
async def run_text(client: XiaozhiClient, text: str):
    await client.send_text(text)
    log("TEXT", f"发送: {text}", "yellow")

    stop_evt = asyncio.Event()
    try:
        await asyncio.wait_for(client.recv_loop(stop_evt), timeout=30)
    except asyncio.TimeoutError:
        log("TEXT", "等待超时", "red")


# ════════════════════════════════════════════════════════
# 主入口
# ════════════════════════════════════════════════════════
async def main(args):
    # 1. OTA 握手
    ota_data = ota_handshake(args.ota_url)
    if args.ota_only:
        return

    ws_cfg = ota_data.get("websocket", {})
    ws_url = ws_cfg.get("url") or ota_data.get("websocket_url")
    token  = ws_cfg.get("token")
    if not ws_url:
        print(c("red", "OTA 响应中没有 websocket.url，无法连接"))
        sys.exit(1)

    # 2. 建立 WebSocket
    client = XiaozhiClient(ws_url, token)
    await client.connect()
    await client.send_hello()
    await client.wait_server_hello()

    # 3. 运行模式
    try:
        if args.text:
            await run_text(client, args.text)
        elif args.file:
            await run_wav(client, args.file)
        else:
            await run_mic(client)
    except KeyboardInterrupt:
        print(c("yellow", "\n退出"))
    finally:
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="小智 ESP32 模拟客户端")
    parser.add_argument("--ota-url",  default=OTA_URL, help="OTA 地址")
    parser.add_argument("--ota-only", action="store_true",  help="只测试 OTA 接口")
    parser.add_argument("--file",     metavar="WAV",        help="发送 WAV 文件")
    parser.add_argument("--text",     metavar="TEXT",       help="发送文本（跳过 ASR）")
    args = parser.parse_args()

    asyncio.run(main(args))
