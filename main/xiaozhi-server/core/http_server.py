import json
import asyncio
from aiohttp import web
from config.logger import setup_logging
from core.api.ota_handler import OTAHandler
from core.api.vision_handler import VisionHandler

TAG = __name__


class SimpleHttpServer:
    def __init__(self, config: dict, ws_server=None):
        self.config = config
        self.ws_server = ws_server
        self.logger = setup_logging()
        self.ota_handler = OTAHandler(config)
        self.vision_handler = VisionHandler(config)

    async def handle_push(self, request):
        """POST /xiaozhi/push — 服务端主动向设备推送语音"""
        try:
            data = await request.json()
        except Exception:
            return web.Response(
                text=json.dumps({"error": "invalid JSON"}),
                content_type="application/json", status=400
            )

        device_id = data.get("device_id", "").strip()
        text = data.get("text", "").strip()

        if not device_id or not text:
            return web.Response(
                text=json.dumps({"error": "device_id and text are required"}),
                content_type="application/json", status=400
            )

        if self.ws_server is None:
            return web.Response(
                text=json.dumps({"error": "ws_server not available"}),
                content_type="application/json", status=500
            )

        conn = self.ws_server.active_connections.get(device_id)
        if conn is None:
            return web.Response(
                text=json.dumps({"error": "device not connected", "device_id": device_id}),
                content_type="application/json", status=404
            )

        try:
            await conn.speak_text(text)
            self.logger.bind(tag=TAG).info(f"推送语音成功 → {device_id}: {text}")
            return web.Response(
                text=json.dumps({"success": True, "device_id": device_id, "text": text}),
                content_type="application/json"
            )
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"推送语音失败 → {device_id}: {e}")
            return web.Response(
                text=json.dumps({"error": str(e)}),
                content_type="application/json", status=500
            )

    def _get_websocket_url(self, local_ip: str, port: int) -> str:
        """获取websocket地址

        Args:
            local_ip: 本地IP地址
            port: 端口号

        Returns:
            str: websocket地址
        """
        server_config = self.config["server"]
        websocket_config = server_config.get("websocket")

        if websocket_config and "你" not in websocket_config:
            return websocket_config
        else:
            return f"ws://{local_ip}:{port}/xiaozhi/v1/"

    async def start(self):
        try:
            server_config = self.config["server"]
            read_config_from_api = self.config.get("read_config_from_api", False)
            host = server_config.get("ip", "0.0.0.0")
            port = int(server_config.get("http_port", 8003))

            if port:
                app = web.Application()

                if not read_config_from_api:
                    # 如果没有开启智控台，只是单模块运行，就需要再添加简单OTA接口，用于下发websocket接口
                    app.add_routes(
                        [
                            web.get("/xiaozhi/ota/", self.ota_handler.handle_get),
                            web.post("/xiaozhi/ota/", self.ota_handler.handle_post),
                            web.options(
                                "/xiaozhi/ota/", self.ota_handler.handle_options
                            ),
                            # 下载接口，仅提供 data/bin/*.bin 下载
                            web.get(
                                "/xiaozhi/ota/download/{filename}",
                                self.ota_handler.handle_download,
                            ),
                            web.options(
                                "/xiaozhi/ota/download/{filename}",
                                self.ota_handler.handle_options,
                            ),
                        ]
                    )
                # 添加路由
                app.add_routes(
                    [
                        web.get("/mcp/vision/explain", self.vision_handler.handle_get),
                        web.post(
                            "/mcp/vision/explain", self.vision_handler.handle_post
                        ),
                        web.options(
                            "/mcp/vision/explain", self.vision_handler.handle_options
                        ),
                        # 服务端主动推送语音接口
                        web.post("/xiaozhi/push", self.handle_push),
                    ]
                )

                # 运行服务
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, host, port)
                await site.start()

                # 保持服务运行
                while True:
                    await asyncio.sleep(3600)  # 每隔 1 小时检查一次
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"HTTP服务器启动失败: {e}")
            import traceback

            self.logger.bind(tag=TAG).error(f"错误堆栈: {traceback.format_exc()}")
            raise
