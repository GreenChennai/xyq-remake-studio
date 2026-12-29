"""模块 2 测试：本地 CLI + Chrome MV3 插件中继系统 (core/browser_bridge.py + extension/)。

全部使用本机临时端口的真实 BrowserBridgeServer 与真实 websockets 模拟扩展端，
不访问外网、不调用云端生视频、不修改 workspace/20261225_video2。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from core.browser_bridge import (
    BridgeClient,
    BrowserBridgeServer,
    encode_files_for_upload,
    generate_token,
    get_or_create_token,
    is_video_request,
    resolve_bridge_config,
    rotate_token,
    save_bridge_assets,
)
from core.schemas import load_config

TOKEN = "0123456789abcdef0123456789abcdef"
EXT_DIR = ROOT / "extension"


class SimExtension:
    """用真实 websockets 连接模拟 Chrome 扩展端。"""

    def __init__(self, ws, *, auto_respond: bool = True, on_command=None) -> None:
        self.ws = ws
        self.auto_respond = auto_respond
        self.on_command = on_command
        self.commands: list[dict] = []
        self.emergency_stops: list[dict] = []
        self.resume_messages: list[dict] = []
        self.command_event = asyncio.Event()
        self.stop_event = asyncio.Event()
        self.resume_event = asyncio.Event()
        self.error: Exception | None = None
        self.task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "command":
                    self.commands.append(msg)
                    self.command_event.set()
                    resp = None
                    if self.on_command is not None:
                        resp = self.on_command(msg)
                        if inspect.isawaitable(resp):
                            resp = await resp
                    if resp is None and self.auto_respond:
                        resp = {"ok": True, "result": {}}
                    if resp is not None:
                        await self.ws.send(
                            json.dumps(
                                {
                                    "type": "result",
                                    "request_id": msg.get("request_id"),
                                    **resp,
                                },
                                ensure_ascii=False,
                            )
                        )
                elif mtype == "emergency_stop":
                    self.emergency_stops.append(msg)
                    self.stop_event.set()
                elif mtype == "resume":
                    self.resume_messages.append(msg)
                    self.resume_event.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover
            self.error = exc

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
            self.task = None
        try:
            await self.ws.close()
        except Exception:
            pass


class BrowserBridgeAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xyq_bridge_test_"))
        self.servers: list[BrowserBridgeServer] = []
        self.exts: list[SimExtension] = []

    async def asyncTearDown(self) -> None:
        for ext in self.exts:
            await ext.close()
        for server in self.servers:
            await server.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    async def _start_server(self, **kwargs) -> BrowserBridgeServer:
        server = BrowserBridgeServer(
            host="127.0.0.1",
            port=0,
            token=kwargs.pop("token", TOKEN),
            token_path=self.tmp / ".bridge_token",
            **kwargs,
        )
        await server.start()
        self.servers.append(server)
        return server

    async def _connect_ext(self, server: BrowserBridgeServer, **kwargs) -> SimExtension:
        url = f"ws://127.0.0.1:{server.bound_port}/ws?token={TOKEN}"
        ws = await connect(url, max_size=None)
        await ws.send(
            json.dumps(
                {
                    "type": "hello",
                    "extension_version": "1.0.0",
                    "tab_url": "https://www.xiaoyunque.com/home",
                    "logged_in": True,
                    "tab_id": 101,
                }
            )
        )
        ack_raw = await asyncio.wait_for(ws.recv(), timeout=5)
        ack = json.loads(ack_raw)
        self.assertEqual(ack.get("type"), "hello_ack")
        self.assertTrue(ack.get("ok"))
        ext = SimExtension(ws, **kwargs)
        self.exts.append(ext)
        return ext

    # -- 1. 令牌鉴权 ------------------------------------------------------

    async def test_invalid_token_rejected_and_valid_handshake(self) -> None:
        server = await self._start_server()
        port = server.bound_port

        # 无效令牌 WebSocket 被 401 拒绝
        with self.assertRaises(InvalidStatus) as ctx:
            bad_ws = await connect(f"ws://127.0.0.1:{port}/ws?token=wrong-token")
            await bad_ws.close()
        self.assertEqual(ctx.exception.response.status_code, 401)

        # 无效令牌 HTTP 控制接口被 401 拒绝
        bad_client = BridgeClient("127.0.0.1", port, "wrong-token")
        res = await asyncio.to_thread(bad_client.status)
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("error"), "UNAUTHORIZED")
        self.assertEqual(res.get("http_status"), 401)

        no_token = BridgeClient("127.0.0.1", port, "")
        res2 = await asyncio.to_thread(no_token.health)
        self.assertEqual(res2.get("http_status"), 401)

        # 有效令牌 HTTP 正常
        client = BridgeClient("127.0.0.1", port, TOKEN)
        health = await asyncio.to_thread(client.health)
        self.assertTrue(health.get("ok"))
        self.assertEqual(health.get("service"), "xyq-browser-bridge")

        # 有效令牌 WebSocket 握手成功并收到 hello_ack
        ext = await self._connect_ext(server)
        status = await asyncio.to_thread(client.status)
        self.assertTrue(status.get("ok"))
        self.assertTrue(status.get("connected"))
        self.assertEqual(status["extension"]["extension_version"], "1.0.0")
        self.assertEqual(status["extension"]["tab_url"], "https://www.xiaoyunque.com/home")
        self.assertTrue(status["extension"]["logged_in"])
        self.assertEqual(status["extension"]["tab_id"], 101)
        self.assertEqual(len(ext.commands), 0)

    # -- 2. 硬锁拦截视频生成 ----------------------------------------------

    async def test_video_generation_hard_blocked(self) -> None:
        server = await self._start_server()
        ext = await self._connect_ext(server)
        client = BridgeClient("127.0.0.1", server.bound_port, TOKEN)

        cases = [
            ("generate_video", {"prompt": "生成一段视频"}),
            ("submit_video", {"prompt": "x"}),
            ("generate_image", {"prompt": "x", "task_type": "video"}),
            ("generate_image", {"prompt": "x", "mode": "video"}),
            ("send_prompt", {"prompt": "x", "media_type": "视频"}),
            ("send_prompt", {"prompt": "x", "preference_label": "视频偏好"}),
            ("send_prompt", {"prompt": "x", "clicks": ["视频偏好"]}),
            ("generate_image", {"prompt": "x", "allow_video": True}),
        ]
        # 直接调用服务端 + HTTP 控制接口双重验证
        for action, payload in cases:
            res = await server.dispatch(action, payload)
            self.assertFalse(res.get("ok"), f"{action} {payload} 应被拦截")
            self.assertEqual(res.get("error"), "VIDEO_GENERATION_BLOCKED")

        http_res = await asyncio.to_thread(
            client.dispatch, "generate_image", {"prompt": "x", "task_type": "video"}
        )
        self.assertFalse(http_res.get("ok"))
        self.assertEqual(http_res.get("error"), "VIDEO_GENERATION_BLOCKED")

        # 被拦截的请求不会触达扩展、也不消耗生图预算
        self.assertEqual(len(ext.commands), 0)
        self.assertEqual(server.image_requests_used, 0)

    # -- 3. 单会话生图预算上限 --------------------------------------------

    async def test_image_budget_exceeded(self) -> None:
        server = await self._start_server(max_image_requests_per_session=2)

        def on_command(msg):
            self.assertEqual(msg["action"], "generate_image")
            return {
                "ok": True,
                "result": {
                    "images": ["https://p11-seeyou-cn.byteimg.com/obj/test.png"],
                    "count": 1,
                },
            }

        ext = await self._connect_ext(server, on_command=on_command)
        client = BridgeClient("127.0.0.1", server.bound_port, TOKEN)

        for idx in range(2):
            res = await asyncio.to_thread(
                client.dispatch, "generate_image", {"prompt": f"图 {idx}", "task_type": "image"}
            )
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(server.image_requests_used, idx + 1)

        third = await asyncio.to_thread(
            client.dispatch, "generate_image", {"prompt": "第三张", "task_type": "image"}
        )
        self.assertFalse(third.get("ok"))
        self.assertEqual(third.get("error"), "IMAGE_BUDGET_EXCEEDED")
        self.assertEqual(third["session"]["image_requests_used"], 2)
        self.assertEqual(third["session"]["max_image_requests_per_session"], 2)
        # 扩展只收到 2 次合法指令
        self.assertEqual(len([c for c in ext.commands if c["action"] == "generate_image"]), 2)
        self.assertEqual(server.image_requests_used, 2)

    # -- 4. 完整闭环：inspect_dom -> 文生图 -> 图生图 -> 落盘去重 ----------

    async def test_full_loop_inspect_text2img_img2img_save_and_dedupe(self) -> None:
        server = await self._start_server(max_image_requests_per_session=10)
        png_text = b"\x89PNG\r\n\x1a\nFAKE_TEXT2IMG_PAYLOAD_001"
        png_ref = b"\x89PNG\r\n\x1a\nFAKE_IMG2IMG_PAYLOAD_002"
        ref_path = self.tmp / "reference.png"
        ref_path.write_bytes(b"\x89PNG\r\n\x1a\nREFERENCE_SOURCE_BYTES")
        expected_ref_b64 = base64.b64encode(ref_path.read_bytes()).decode("ascii")

        seen_payloads: list[dict] = []

        def on_command(msg):
            action = msg["action"]
            payload = msg.get("payload") or {}
            if action == "inspect_dom":
                return {
                    "ok": True,
                    "result": {
                        "url": "https://www.xiaoyunque.com/home",
                        "title": "小云雀",
                        "logged_in": True,
                        "prompt_input": {"tag": "textarea", "placeholder": "描述你的想法"},
                        "textarea_count": 1,
                        "byteimg_image_count": 3,
                        "key_elements": {
                            "add_material": {"count": 1, "visible": True},
                            "model_preference": {"count": 1, "visible": True},
                            "send_button": {"count": 1, "visible": True},
                        },
                        "buttons": ["图片偏好", "创作"],
                    },
                }
            if action == "generate_image":
                seen_payloads.append(payload)
                has_ref = bool(payload.get("reference_files"))
                data = png_ref if has_ref else png_text
                fname = "img2img.png" if has_ref else "text2img.png"
                url = f"https://p11-seeyou-cn.byteimg.com/obj/{fname}"
                return {
                    "ok": True,
                    "result": {
                        "images": [url],
                        "urls": [url],
                        "count": 1,
                        "agent_reply": "已按你的描述生成图片。",
                        "assets": [
                            {
                                "url": url,
                                "filename": fname,
                                "mime_type": "image/png",
                                "base64": base64.b64encode(data).decode("ascii"),
                                "size_bytes": len(data),
                            }
                        ],
                    },
                }
            return {"ok": False, "error": "UNEXPECTED_COMMAND"}

        ext = await self._connect_ext(server, on_command=on_command)
        client = BridgeClient("127.0.0.1", server.bound_port, TOKEN)

        # 4.1 inspect_dom
        inspected = await asyncio.to_thread(client.dispatch, "inspect_dom", {})
        self.assertTrue(inspected.get("ok"), inspected)
        self.assertEqual(inspected["result"]["url"], "https://www.xiaoyunque.com/home")
        self.assertTrue(inspected["result"]["logged_in"])
        self.assertEqual(inspected["result"]["byteimg_image_count"], 3)

        # 4.2 文生图 -> base64 图片落盘 + bridge_delivery.json
        text_res = await asyncio.to_thread(
            client.dispatch, "generate_image", {"prompt": "一只橘猫在窗台", "task_type": "image"}
        )
        self.assertTrue(text_res.get("ok"), text_res)
        assets = text_res["result"]["assets"]
        self.assertEqual(len(assets), 1)
        out_text = self.tmp / "out_text2img"
        saved_text = save_bridge_assets(assets, out_text)
        self.assertEqual(saved_text["saved_count"], 1)
        delivery_file = Path(saved_text["delivery_file"])
        self.assertTrue(delivery_file.exists())
        self.assertEqual(delivery_file.name, "bridge_delivery.json")
        manifest = json.loads(delivery_file.read_text(encoding="utf-8"))
        self.assertEqual(manifest["count"], 1)
        entry = manifest["assets"][0]
        self.assertEqual(entry["sha256"], hashlib.sha256(png_text).hexdigest())
        self.assertEqual(Path(entry["path"]).read_bytes(), png_text)
        self.assertEqual(entry["filename"], "text2img.png")

        # 4.3 带 --ref-image 图生图：验证参考图 base64 透传与结果落盘
        encoded = encode_files_for_upload([ref_path])
        self.assertEqual(len(encoded), 1)
        self.assertEqual(encoded[0]["filename"], "reference.png")
        self.assertEqual(encoded[0]["base64"], expected_ref_b64)
        self.assertEqual(encoded[0]["mime_type"], "image/png")
        self.assertEqual(encoded[0]["size_bytes"], ref_path.stat().st_size)

        ref_res = await asyncio.to_thread(
            client.dispatch,
            "generate_image",
            {
                "prompt": "改成水彩风格",
                "task_type": "image",
                "reference_files": encoded,
            },
        )
        self.assertTrue(ref_res.get("ok"), ref_res)
        self.assertEqual(len(seen_payloads), 2)
        forwarded_refs = seen_payloads[1].get("reference_files")
        self.assertIsInstance(forwarded_refs, list)
        self.assertEqual(forwarded_refs[0]["base64"], expected_ref_b64)
        self.assertEqual(forwarded_refs[0]["filename"], "reference.png")

        out_ref = self.tmp / "out_img2img"
        saved_ref = save_bridge_assets(ref_res["result"]["assets"], out_ref)
        self.assertEqual(saved_ref["saved_count"], 1)
        self.assertEqual(len(saved_ref["assets"]), 1)
        stored = Path(saved_ref["assets"][0]["path"])
        self.assertTrue(stored.exists())
        self.assertEqual(stored.read_bytes(), png_ref)
        self.assertEqual(saved_ref["assets"][0]["sha256"], hashlib.sha256(png_ref).hexdigest())

        # 4.4 SHA-256 去重：相同图片再次保存不产生新文件
        again = save_bridge_assets(ref_res["result"]["assets"], out_ref)
        self.assertEqual(again["saved_count"], 0)
        self.assertEqual(again["skipped_duplicates"], 1)
        self.assertEqual(again["count"], 1)
        png_files = [p for p in out_ref.iterdir() if p.suffix == ".png"]
        self.assertEqual(len(png_files), 1)
        manifest2 = json.loads((out_ref / "bridge_delivery.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest2["count"], 1)

        self.assertEqual(server.image_requests_used, 2)
        self.assertIsNone(ext.error)

    # -- 5. 紧急停止 /stop -------------------------------------------------

    async def test_emergency_stop_blocks_and_cancels_pending(self) -> None:
        server = await self._start_server(command_timeout_seconds=30)
        ext = await self._connect_ext(server, auto_respond=False)
        client = BridgeClient("127.0.0.1", server.bound_port, TOKEN)

        pending_task = asyncio.create_task(
            server.dispatch("send_prompt", {"prompt": "等待中的提示词"})
        )
        await asyncio.wait_for(ext.command_event.wait(), timeout=5)
        self.assertEqual(len(ext.commands), 1)
        self.assertGreaterEqual(server.build_status()["pending_count"], 1)

        stop_res = await asyncio.to_thread(client.stop)
        self.assertTrue(stop_res.get("ok"))
        self.assertTrue(stop_res.get("stopped"))
        self.assertEqual(stop_res.get("pushed_to_extensions"), 1)
        self.assertEqual(stop_res.get("cancelled_pending"), 1)

        pending_res = await asyncio.wait_for(pending_task, timeout=5)
        self.assertFalse(pending_res.get("ok"))
        self.assertEqual(pending_res.get("error"), "EMERGENCY_STOPPED")

        await asyncio.wait_for(ext.stop_event.wait(), timeout=5)
        self.assertEqual(len(ext.emergency_stops), 1)
        self.assertEqual(ext.emergency_stops[0]["type"], "emergency_stop")

        # 停止后所有新指令一律拒绝
        blocked = await asyncio.to_thread(client.dispatch, "inspect_dom", {})
        self.assertFalse(blocked.get("ok"))
        self.assertEqual(blocked.get("error"), "EMERGENCY_STOPPED")
        status = await asyncio.to_thread(client.status)
        self.assertTrue(status["session"]["emergency_stopped"])

        # 恢复：POST /stop {"resume": true} 解除锁定并通知扩展
        resumed = await asyncio.to_thread(client._request, "POST", "/stop", {"resume": True})
        self.assertTrue(resumed.get("ok"))
        self.assertFalse(resumed.get("emergency_stopped"))
        await asyncio.wait_for(ext.resume_event.wait(), timeout=5)
        self.assertEqual(len(ext.resume_messages), 1)
        status2 = await asyncio.to_thread(client.status)
        self.assertFalse(status2["session"]["emergency_stopped"])

    async def test_no_extension_connected_error(self) -> None:
        server = await self._start_server()
        res = await server.dispatch("inspect_dom", {})
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("error"), "NO_EXTENSION_CONNECTED")


class BrowserBridgeUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="xyq_bridge_unit_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 令牌 --------------------------------------------------------------

    def test_token_create_read_rotate(self) -> None:
        token_path = self.tmp / "workspace" / ".bridge_token"
        token1 = get_or_create_token(token_path)
        self.assertEqual(len(token1), 32)
        int(token1, 16)  # 十六进制
        self.assertTrue(token_path.exists())
        self.assertEqual(get_or_create_token(token_path), token1)

        token2 = rotate_token(token_path)
        self.assertEqual(len(token2), 32)
        self.assertNotEqual(token1, token2)
        self.assertEqual(token_path.read_text(encoding="utf-8").strip(), token2)
        self.assertEqual(get_or_create_token(token_path), token2)

        # 多次生成均应为 32 位且不重复
        self.assertEqual(len(generate_token()), 32)
        self.assertNotEqual(generate_token(), generate_token())

    # -- 本地素材编码 ------------------------------------------------------

    def test_encode_files_for_upload(self) -> None:
        img = self.tmp / "素材.png"
        payload = b"\x89PNG\r\n\x1a\nTEST_IMAGE_BYTES"
        img.write_bytes(payload)
        encoded = encode_files_for_upload([img])
        self.assertEqual(len(encoded), 1)
        item = encoded[0]
        self.assertEqual(item["filename"], "素材.png")
        self.assertEqual(item["mime_type"], "image/png")
        self.assertEqual(item["size_bytes"], len(payload))
        self.assertEqual(base64.b64decode(item["base64"]), payload)

        # 单文件大小限制（<=25MB，默认），通过参数验证超限拒绝
        with self.assertRaises(ValueError):
            encode_files_for_upload([img], max_size_bytes=2)

        # 不存在的文件
        with self.assertRaises(FileNotFoundError):
            encode_files_for_upload([self.tmp / "missing.png"])

        # 非图片类型拒绝
        txt = self.tmp / "note.txt"
        txt.write_text("not an image", encoding="utf-8")
        with self.assertRaises(ValueError):
            encode_files_for_upload([txt])

    def test_save_bridge_assets_dedupe_and_conflict(self) -> None:
        out_dir = self.tmp / "out"
        data_a = b"AAAA_PNG_DATA"
        data_b = b"BBBB_PNG_DATA"
        asset_a = {
            "filename": "same.png",
            "mime_type": "image/png",
            "base64": base64.b64encode(data_a).decode("ascii"),
            "url": "https://p11-seeyou-cn.byteimg.com/a.png",
        }
        asset_b = {
            "filename": "same.png",
            "mime_type": "image/png",
            "base64": base64.b64encode(data_b).decode("ascii"),
            "url": "https://p11-seeyou-cn.byteimg.com/b.png",
        }
        result = save_bridge_assets([asset_a, asset_b], out_dir)
        self.assertEqual(result["saved_count"], 2)
        self.assertEqual(result["count"], 2)
        names = sorted(e["filename"] for e in result["assets"])
        self.assertEqual(names, ["same.png", f"same_{hashlib.sha256(data_b).hexdigest()[:8]}.png"])
        self.assertTrue((out_dir / "bridge_delivery.json").exists())

        # 重复提交相同图片 -> 全部去重
        dup = save_bridge_assets([asset_a, asset_b], out_dir)
        self.assertEqual(dup["saved_count"], 0)
        self.assertEqual(dup["skipped_duplicates"], 2)
        self.assertEqual(dup["count"], 2)
        files = sorted(p.name for p in out_dir.iterdir() if p.name != "bridge_delivery.json")
        self.assertEqual(len(files), 2)

    # -- 配置与视频判定 ----------------------------------------------------

    def test_resolve_bridge_config_defaults(self) -> None:
        cfg = resolve_bridge_config({}, self.tmp)
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["port"], 18765)
        self.assertFalse(cfg["allow_video_generation"])
        self.assertEqual(cfg["max_image_requests_per_session"], 10)
        self.assertEqual(cfg["command_timeout_seconds"], 180)
        self.assertEqual(Path(cfg["token_file"]), self.tmp / "workspace" / ".bridge_token")

        cfg2 = resolve_bridge_config(
            {
                "browser_bridge": {
                    "host": "127.0.0.1",
                    "port": 19000,
                    "token_file": "wd/tok",
                    "allow_video_generation": False,
                    "max_image_requests_per_session": 3,
                    "command_timeout_seconds": 45,
                }
            },
            self.tmp,
        )
        self.assertEqual(cfg2["port"], 19000)
        self.assertEqual(cfg2["max_image_requests_per_session"], 3)
        self.assertEqual(cfg2["command_timeout_seconds"], 45)
        self.assertEqual(Path(cfg2["token_file"]), self.tmp / "wd" / "tok")

        # 仅本机回环允许监听
        with self.assertRaises(ValueError):
            BrowserBridgeServer(host="0.0.0.0", port=0, token=TOKEN)

    def test_is_video_request(self) -> None:
        self.assertTrue(is_video_request("generate_video", {}))
        self.assertTrue(is_video_request("submit_video", {}))
        self.assertTrue(is_video_request("generate_image", {"task_type": "video"}))
        self.assertTrue(is_video_request("generate_image", {"task_type": "VIDEO"}))
        self.assertTrue(is_video_request("send_prompt", {"preference_label": "视频偏好"}))
        self.assertTrue(is_video_request("send_prompt", {"clicks": ["视频偏好"]}))
        self.assertTrue(is_video_request("send_prompt", {"allow_video": True}))
        self.assertFalse(is_video_request("generate_image", {"prompt": "一只猫", "task_type": "image"}))
        self.assertFalse(is_video_request("inspect_dom", {}))
        self.assertFalse(is_video_request("download_assets", {"urls": ["https://x.byteimg.com/a.png"]}))

    def test_config_yaml_browser_bridge_block(self) -> None:
        config = load_config(ROOT / "config.yaml")
        block = config.get("browser_bridge")
        self.assertIsInstance(block, dict)
        self.assertEqual(block["host"], "127.0.0.1")
        self.assertEqual(block["port"], 18765)
        self.assertEqual(block["token_file"], "workspace/.bridge_token")
        self.assertIs(block["allow_video_generation"], False)
        self.assertEqual(block["max_image_requests_per_session"], 10)
        self.assertEqual(block["command_timeout_seconds"], 180)

    def test_run_py_bridge_cli_parser_and_token_command(self) -> None:
        import run as run_module

        parser = run_module.build_parser()
        args = parser.parse_args(
            ["bridge", "generate-image", "--prompt", "测试", "--ref-image", "a.png", "--ref-image", "b.png", "--out-dir", "out"]
        )
        self.assertEqual(args.command, "bridge")
        self.assertEqual(args.bridge_action, "generate-image")
        self.assertEqual(args.prompt, "测试")
        self.assertEqual(args.ref_image, ["a.png", "b.png"])
        self.assertEqual(args.out_dir, "out")

        # 子命令齐全
        for sub_argv in (
            ["bridge", "serve"],
            ["bridge", "token"],
            ["bridge", "token", "--rotate"],
            ["bridge", "status", "--json"],
            ["bridge", "inspect", "--json"],
            ["bridge", "generate-image", "--prompt", "x", "--project", "demo"],
            ["bridge", "stop"],
        ):
            parsed = parser.parse_args(sub_argv)
            self.assertEqual(parsed.command, "bridge")

        # 真实子进程运行 `run.py bridge token`，使用临时 config 避免污染项目 workspace
        cfg = load_config(ROOT / "config.yaml")
        tok_file = self.tmp / "cli_token.txt"
        cfg["browser_bridge"]["token_file"] = str(tok_file)
        cfg_path = self.tmp / "config.yaml"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        proc = subprocess.run(
            [sys.executable, str(ROOT / "run.py"), "--config", str(cfg_path), "bridge", "token"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first_line = proc.stdout.strip().splitlines()[0].strip()
        self.assertEqual(len(first_line), 32)
        self.assertEqual(tok_file.read_text(encoding="utf-8").strip(), first_line)

        proc2 = subprocess.run(
            [sys.executable, str(ROOT / "run.py"), "--config", str(cfg_path), "bridge", "token", "--rotate"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        rotated = proc2.stdout.strip().splitlines()[0].strip()
        self.assertEqual(len(rotated), 32)
        self.assertNotEqual(rotated, first_line)
        self.assertEqual(tok_file.read_text(encoding="utf-8").strip(), rotated)


class ExtensionStaticTests(unittest.TestCase):
    def test_manifest_json_valid_and_required_fields(self) -> None:
        manifest_path = EXT_DIR / "manifest.json"
        self.assertTrue(manifest_path.exists())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("manifest_version"), 3)
        self.assertTrue(manifest.get("name"))
        self.assertTrue(manifest.get("version"))

        permissions = set(manifest.get("permissions") or [])
        for required in ("tabs", "scripting", "storage", "alarms", "downloads"):
            self.assertIn(required, permissions, f"manifest 缺少权限 {required}")

        host_permissions = set(manifest.get("host_permissions") or [])
        for required in (
            "https://www.xiaoyunque.com/*",
            "https://xiaoyunque.com/*",
            "https://*.byteimg.com/*",
            "http://127.0.0.1/*",
        ):
            self.assertIn(required, host_permissions, f"manifest 缺少 host_permission {required}")

        background = manifest.get("background") or {}
        self.assertEqual(background.get("service_worker"), "background.js")
        self.assertTrue((EXT_DIR / background["service_worker"]).exists())

        action = manifest.get("action") or {}
        self.assertEqual(action.get("default_popup"), "popup.html")
        self.assertTrue((EXT_DIR / action["default_popup"]).exists())

        content_scripts = manifest.get("content_scripts") or []
        self.assertGreaterEqual(len(content_scripts), 1)
        cs = content_scripts[0]
        self.assertIn("https://www.xiaoyunque.com/*", cs.get("matches") or [])
        self.assertIn("https://xiaoyunque.com/*", cs.get("matches") or [])
        self.assertIn("content_xyq.js", cs.get("js") or [])
        for js in cs.get("js") or []:
            self.assertTrue((EXT_DIR / js).exists())

        # 引用的文件均存在
        for name in ("popup.js", "popup.html", "content_xyq.js", "background.js", "README.md"):
            self.assertTrue((EXT_DIR / name).exists(), f"extension/{name} 缺失")

    def test_extension_js_syntax_via_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("本机未安装 node，跳过 node --check 语法检查")
        js_files = sorted(EXT_DIR.glob("*.js"))
        self.assertGreaterEqual(len(js_files), 3)
        for js_file in js_files:
            proc = subprocess.run(
                [node, "--check", str(js_file)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node --check 失败: {js_file.name}\n{proc.stderr}",
            )

    def test_content_script_hard_locks_and_semantic_locators(self) -> None:
        content = (EXT_DIR / "content_xyq.js").read_text(encoding="utf-8")
        # 视频双重硬锁
        self.assertIn("VIDEO_GENERATION_BLOCKED", content)
        self.assertIn("视频偏好", content)
        self.assertIn("isVideoCommand", content)
        self.assertIn("emergency_stop", content)
        # React 受控输入框原生 setter + InputEvent
        self.assertIn("Object.getOwnPropertyDescriptor", content)
        self.assertIn("HTMLTextAreaElement.prototype", content)
        self.assertIn('InputEvent("input"', content)
        self.assertIn("bubbles: true", content)
        # 语义定位（非混淆类名）
        self.assertIn('[aria-label="添加素材"]', content)
        self.assertIn('[aria-label*="发送"]', content)
        self.assertIn("byteimg.com", content)
        self.assertIn("naturalWidth", content)
        self.assertIn("MutationObserver", content)
        self.assertIn("DataTransfer", content)
        self.assertIn('textarea', content)
        self.assertIn('contenteditable="true"', content)
        self.assertIn('input[type="file"]', content)

        background = (EXT_DIR / "background.js").read_text(encoding="utf-8")
        self.assertIn("VIDEO_GENERATION_BLOCKED", background)
        self.assertIn("emergency_stop", background)
        self.assertIn("chrome.alarms", background)
        self.assertIn("chrome.storage.local", background)
        self.assertIn("chrome.tabs.sendMessage", background)
        self.assertIn("fetch(", background)
        self.assertIn("btoa(", background)
        self.assertIn("credentials", background)
        self.assertIn("Math.pow(2", background)  # 指数退避重连

        popup = (EXT_DIR / "popup.html").read_text(encoding="utf-8")
        self.assertIn("紧急停止", popup)
        self.assertIn("配对令牌", popup)


if __name__ == "__main__":
    unittest.main()
