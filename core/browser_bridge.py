"""本地 Python Bridge + Chrome MV3 浏览器插件中继系统（目标站点 www.xiaoyunque.com）。

单端口 asyncio 服务（默认 127.0.0.1:18765）：
  - WebSocket `/ws`：Chrome 扩展连接通道（由 websockets 17.x 的 process_request 鉴权）
  - 本地 HTTP 控制接口：`/health`、`/status`、`/dispatch`、`POST /stop`

安全红线（硬编码）：
  1. 默认彻底禁止视频生成（allow_video_generation=False），任何视频指令返回 VIDEO_GENERATION_BLOCKED；
  2. 单会话生图请求上限（默认 10），超限返回 IMAGE_BUDGET_EXCEEDED；
  3. 仅绑定本机回环地址 + 32 位随机配对令牌鉴权。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import math
import mimetypes
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SERVER_VERSION = "2.0.0"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
DEFAULT_TOKEN_FILENAME = ".bridge_token"
DEFAULT_MAX_IMAGE_REQUESTS = 10
DEFAULT_COMMAND_TIMEOUT_SECONDS = 180
MAX_UPLOAD_FILE_BYTES = 25 * 1024 * 1024
MAX_WS_MESSAGE_BYTES = 80 * 1024 * 1024
MAX_HTTP_HEADER_BYTES = 64 * 1024
MAX_HTTP_BODY_BYTES = 80 * 1024 * 1024

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
    ".avif",
}

IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".avif": "image/avif",
}

SUPPORTED_ACTIONS = {
    "inspect_dom",
    "check_login",
    "get_credits",
    "get_progress",
    "discover_models_and_pricing",
    "inspect_task_center",
    "select_mode",
    "select_model",
    "list_tabs",
    "open_tab",
    "switch_tab",
    "close_tab",
    "reload_tab",
    "navigate_tab",
    "upload_files",
    "send_prompt",
    "generate_image",
    "generate_audio",
    "agent_chat",
    "download_assets",
    "cancel_task",
}

READONLY_INSPECT_ACTIONS = {
    "discover_models_and_pricing",
    "inspect_dom",
    "inspect_task_center",
    "get_credits",
    "get_progress",
    "check_login",
    "list_tabs",
    "open_tab",
    "switch_tab",
    "close_tab",
    "reload_tab",
    "navigate_tab",
}

BLOCKED_VIDEO_ACTIONS = {
    "generate_video",
    "submit_video",
    "gen_video",
    "create_video",
    "video_generation",
    "video_generate",
    "click_video_preference",
}

VIDEO_STATE_FIELDS = (
    "task_type",
    "mode",
    "media_type",
    "generation_type",
    "output_type",
    "kind",
    "preference",
    "prefer",
    "target_type",
)

VIDEO_TRUTHY_FIELDS = (
    "allow_video",
    "video",
    "video_generation",
    "generate_video",
    "video_preference",
    "prefer_video",
    "use_video",
)

VIDEO_CLICK_FIELDS = (
    "click_text",
    "target_text",
    "preference_label",
    "button_text",
    "mode_label",
    "label",
)

_VIDEO_TEXT_MARKERS = ("视频", "video")


class BridgeError(RuntimeError):
    """Bridge 通用异常。"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_VIDEO_MODEL_MARKERS = (
    "seedance",
    "happyhorse",
    "happywan",
    "影灵",
    "wan 3.0",
    "wan3.0",
)

_ALLOWED_ASSET_HOST_KEYWORDS = (
    "byteimg",
    "volces",
    "ibytedtos",
    "toutiaoimg",
    "pstatp",
    "xiaoyunque",
    "bytecdn",
)


def _validate_download_urls(urls: Any) -> str | None:
    """校验 download_assets URL 白名单（仅允许可信媒体 CDN 的 https 链接，防 SSRF）。"""
    if not isinstance(urls, list):
        return "urls 必须为数组"
    if len(urls) > 30:
        return f"单次下载 URL 数量过多 ({len(urls)} > 30)"
    for raw in urls:
        if not isinstance(raw, str) or not raw.strip():
            return "urls 中存在空链接"
        u = raw.strip()
        if u.startswith("blob:") or u.startswith("data:"):
            continue
        parsed = urllib.parse.urlparse(u)
        if parsed.scheme != "https":
            return f"仅允许 https 媒体链接，已拦截: {u[:80]}"
        host = (parsed.hostname or "").lower()
        if not host or host == "localhost" or host.endswith(".local"):
            return f"禁止抓取本机/内网地址: {host}"
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return f"禁止抓取内网 IP: {host}"
        except ValueError:
            pass
        parts = host.split(".")
        if len(parts) < 2 or not any(kw in parts[-2] for kw in _ALLOWED_ASSET_HOST_KEYWORDS):
            return f"域名不在允许的媒体 CDN 白名单内: {host}"
    return None


def is_video_request(action: str, payload: Any) -> bool:
    """判断指令是否触碰视频生成红线（Python Bridge 侧硬锁）。"""
    act = str(action or "").strip().lower()
    if not act:
        return True
    if act in READONLY_INSPECT_ACTIONS:
        return False
    if act in BLOCKED_VIDEO_ACTIONS or "video" in act:
        return True
    if not isinstance(payload, dict):
        return False
    for key in VIDEO_STATE_FIELDS:
        value = payload.get(key)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if any(marker in lowered for marker in _VIDEO_TEXT_MARKERS):
                return True
    for key in ("model", "agent_mode"):
        value = payload.get(key)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if any(marker in lowered for marker in _VIDEO_TEXT_MARKERS) or any(
                marker in lowered for marker in _VIDEO_MODEL_MARKERS
            ):
                return True
    for key in VIDEO_TRUTHY_FIELDS:
        if payload.get(key):
            return True
    for key in VIDEO_CLICK_FIELDS:
        value = payload.get(key)
        if isinstance(value, str) and any(marker in value.lower() for marker in _VIDEO_TEXT_MARKERS):
            return True
    clicks = payload.get("clicks")
    if isinstance(clicks, list):
        for item in clicks:
            if isinstance(item, str):
                if any(marker in item.lower() for marker in _VIDEO_TEXT_MARKERS):
                    return True
            elif isinstance(item, dict):
                for value in item.values():
                    if isinstance(value, str) and any(
                        marker in value.lower() for marker in _VIDEO_TEXT_MARKERS
                    ):
                        return True
    return False


# ---------------------------------------------------------------------------
# 配对令牌管理
# ---------------------------------------------------------------------------


def generate_token() -> str:
    """生成 32 位十六进制随机配对令牌（secrets.token_hex(16)）。"""
    return secrets.token_hex(16)


def get_or_create_token(token_path: str | Path) -> str:
    """读取已有令牌，不存在或为空时创建新的 32 位令牌并写入文件。"""
    path = Path(token_path)
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 16:
            return token
    token = generate_token()
    _write_token(path, token)
    return token


def rotate_token(token_path: str | Path) -> str:
    """强制轮换令牌并覆盖写入令牌文件。"""
    token = generate_token()
    _write_token(Path(token_path), token)
    return token


def _write_token(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 本地素材编解码与落盘
# ---------------------------------------------------------------------------


def encode_files_for_upload(
    paths: list[str | Path] | str | Path,
    max_size_bytes: int = MAX_UPLOAD_FILE_BYTES,
) -> list[dict[str, Any]]:
    """将本地图片编码为插件上传所需的 {filename, mime_type, base64, size_bytes} 列表。"""
    if isinstance(paths, (str, Path)):
        paths = [paths]
    encoded: list[dict[str, Any]] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.exists():
            raise FileNotFoundError(f"参考图片不存在: {path}")
        if not path.is_file():
            raise ValueError(f"参考图片不是文件: {path}")
        suffix = path.suffix.lower()
        mime_type = IMAGE_MIME_TYPES.get(suffix) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if suffix not in IMAGE_EXTENSIONS and not mime_type.startswith("image/"):
            raise ValueError(f"不支持的参考素材类型（仅图片）: {path}")
        size_bytes = path.stat().st_size
        if size_bytes > max_size_bytes:
            raise ValueError(
                f"参考图片超过单文件大小上限 {max_size_bytes // (1024 * 1024)}MB: {path.name} ({size_bytes} bytes)"
            )
        data = path.read_bytes()
        encoded.append(
            {
                "filename": path.name,
                "mime_type": mime_type,
                "base64": base64.b64encode(data).decode("ascii"),
                "size_bytes": len(data),
            }
        )
    return encoded


def _decode_base64_payload(value: str) -> bytes:
    text = (value or "").strip()
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    text = "".join(text.split())
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"插件回传的 base64 图片数据非法: {exc}") from exc


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = Path(str(name or "")).name
    cleaned = "".join(ch for ch in cleaned if ch.isalnum() or ch in "._-")
    return cleaned or fallback


def save_bridge_assets(assets: list[dict[str, Any]], out_dir: str | Path) -> dict[str, Any]:
    """将插件回传的 base64 图片保存到本地目录，按 SHA-256 去重并写出 bridge_delivery.json。"""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = target_dir / "bridge_delivery.json"

    entries: list[dict[str, Any]] = []
    hash_index: dict[str, dict[str, Any]] = {}
    if manifest_path.exists():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            for entry in existing.get("assets", []) or []:
                if isinstance(entry, dict) and entry.get("sha256"):
                    entries.append(entry)
                    hash_index[entry["sha256"]] = entry
        except (json.JSONDecodeError, OSError):
            entries = []
            hash_index = {}

    saved: list[dict[str, Any]] = []
    skipped = 0
    for idx, asset in enumerate(assets or []):
        if not isinstance(asset, dict):
            continue
        b64 = asset.get("base64") or asset.get("data") or asset.get("data_url")
        if not b64:
            continue
        data = _decode_base64_payload(str(b64))
        sha256 = hashlib.sha256(data).hexdigest()
        existing_entry = hash_index.get(sha256)
        if existing_entry is not None and (target_dir / existing_entry["filename"]).exists():
            skipped += 1
            continue

        def _detect_ext(raw: bytes, fallback_ext: str) -> str:
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                return ".png"
            if raw.startswith(b"\xff\xd8\xff"):
                return ".jpg"
            if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
                return ".webp"
            if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
                return ".wav"
            if raw.startswith((b"GIF87a", b"GIF89a")):
                return ".gif"
            if raw.startswith(b"ID3") or raw.startswith((b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
                return ".mp3"
            if len(raw) >= 12 and raw[4:8] == b"ftyp":
                return ".m4a"
            return fallback_ext

        mime_type = str(asset.get("mime_type") or "image/png")
        ext = mimetypes.guess_extension(mime_type) or ".png"
        if ext in (".jpe", ".jpeg"):
            ext = ".jpg"
        elif mime_type.startswith("audio/mpeg"):
            ext = ".mp3"
        elif mime_type.startswith("audio/wav"):
            ext = ".wav"
        ext = _detect_ext(data, ext)
        fallback = f"{sha256[:16]}{ext}"
        filename = _safe_filename(str(asset.get("filename") or ""), fallback)
        cur_suffix = Path(filename).suffix.lower()
        if not cur_suffix:
            filename = filename + ext
        elif cur_suffix in (".image", ".bin", ".octet-stream"):
            filename = str(Path(filename).with_suffix(ext))
        dest = target_dir / filename
        if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() != sha256:
            stem = Path(filename).stem
            suffix = Path(filename).suffix
            filename = f"{stem}_{sha256[:8]}{suffix}"
            dest = target_dir / filename
        if not dest.exists():
            dest.write_bytes(data)

        entry = {
            "filename": filename,
            "path": str(dest),
            "sha256": sha256,
            "size_bytes": len(data),
            "mime_type": mime_type,
            "url": str(asset.get("url") or ""),
            "source_filename": str(asset.get("filename") or ""),
            "index": idx,
            "saved_at": _utc_now_iso(),
        }
        entries.append(entry)
        hash_index[sha256] = entry
        saved.append(entry)

    manifest = {
        "generated_at": _utc_now_iso(),
        "out_dir": str(target_dir.resolve()),
        "count": len(entries),
        "saved_count": len(saved),
        "skipped_duplicates": skipped,
        "assets": entries,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "out_dir": str(target_dir),
        "delivery_file": str(manifest_path),
        "count": len(entries),
        "saved": [e["path"] for e in saved],
        "saved_count": len(saved),
        "skipped_duplicates": skipped,
        "assets": entries,
    }


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def resolve_bridge_config(config: dict[str, Any] | None, root_dir: str | Path) -> dict[str, Any]:
    """从 config.yaml 的 browser_bridge 配置块解析 Bridge 参数并落实安全默认值。"""
    cfg = dict((config or {}).get("browser_bridge", {}) or {})
    token_file = str(cfg.get("token_file") or f"workspace/{DEFAULT_TOKEN_FILENAME}")
    token_path = Path(token_file)
    if not token_path.is_absolute():
        token_path = Path(root_dir) / token_path
    allow_video = cfg.get("allow_video_generation", False)
    if allow_video is not False:
        # 只有显式布尔值 True 才允许，其余一律按禁止处理
        allow_video = allow_video is True
    try:
        max_images = int(cfg.get("max_image_requests_per_session", DEFAULT_MAX_IMAGE_REQUESTS))
    except (TypeError, ValueError):
        max_images = DEFAULT_MAX_IMAGE_REQUESTS
    if max_images < 0:
        max_images = 0
    try:
        cmd_timeout = float(
            cfg.get("command_timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS)
        )
    except (TypeError, ValueError):
        cmd_timeout = float(DEFAULT_COMMAND_TIMEOUT_SECONDS)
    if cmd_timeout <= 0:
        cmd_timeout = float(DEFAULT_COMMAND_TIMEOUT_SECONDS)
    return {
        "host": str(cfg.get("host") or DEFAULT_HOST),
        "port": int(cfg.get("port") or DEFAULT_PORT),
        "token_file": str(token_path),
        "allow_video_generation": bool(allow_video),
        "max_image_requests_per_session": max_images,
        "command_timeout_seconds": cmd_timeout,
    }


# ---------------------------------------------------------------------------
# Bridge 服务端
# ---------------------------------------------------------------------------


class BrowserBridgeServer:
    """单端口 WebSocket + HTTP 控制服务。"""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str | None = None,
        token_path: str | Path | None = None,
        allow_video_generation: bool = False,
        max_image_requests_per_session: int = DEFAULT_MAX_IMAGE_REQUESTS,
        command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    ) -> None:
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("安全红线：BrowserBridgeServer 仅允许监听本机回环地址")
        self.host = host
        if token is None:
            if token_path is None:
                token_path = Path("workspace") / DEFAULT_TOKEN_FILENAME
            token = get_or_create_token(token_path)
        self.token = str(token)
        self.token_path = Path(token_path) if token_path is not None else None
        self.allow_video_generation = bool(allow_video_generation)
        self.max_image_requests_per_session = int(max_image_requests_per_session)
        self.command_timeout_seconds = float(command_timeout_seconds)

        self._ws_server: Any = None
        self._http_server: asyncio.AbstractServer | None = None
        self._ws_port: int = 0
        self.requested_port = int(port)
        self.bound_port = int(port)

        self._clients: dict[Any, dict[str, Any]] = {}
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pending_owner: dict[str, Any] = {}
        self._image_requests_used = 0
        self._emergency_stopped = False
        self._recent_tasks: list[dict[str, Any]] = []
        self._started = False
        self._serve_stop_event: asyncio.Event | None = None

    # -- 生命周期 ---------------------------------------------------------

    async def start(self) -> "BrowserBridgeServer":
        if self._started:
            return self
        from websockets.asyncio.server import serve  # type: ignore

        self._ws_server = await serve(
            self._ws_handler,
            "127.0.0.1",
            0,
            process_request=self._process_request,
            max_size=MAX_WS_MESSAGE_BYTES,
        )
        sockets = list(getattr(self._ws_server, "sockets", []) or [])
        self._ws_port = sockets[0].getsockname()[1]
        self._http_server = await asyncio.start_server(
            self._handle_tcp, self.host, self.requested_port
        )
        http_sockets = list(self._http_server.sockets or [])
        self.bound_port = http_sockets[0].getsockname()[1] if http_sockets else self.requested_port
        self._started = True
        return self

    @property
    def port(self) -> int:
        return self.bound_port

    async def close(self) -> None:
        self._started = False
        if self._emergency_stopped:
            pass
        for rid, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_result(
                    {"ok": False, "error": "BRIDGE_CLOSED", "message": "Bridge 服务已关闭"}
                )
        self._pending.clear()
        self._pending_owner.clear()
        for ws in list(self._clients.keys()):
            try:
                await ws.close()
            except Exception:
                pass
        self._clients.clear()
        if self._ws_server is not None:
            try:
                self._ws_server.close()
                await self._ws_server.wait_closed()
            except Exception:
                pass
            self._ws_server = None
        if self._http_server is not None:
            self._http_server.close()
            try:
                await self._http_server.wait_closed()
            except Exception:
                pass
            self._http_server = None
        if self._serve_stop_event is not None:
            self._serve_stop_event.set()

    async def serve_forever(self) -> None:
        await self.start()
        self._serve_stop_event = asyncio.Event()
        try:
            await self._serve_stop_event.wait()
        finally:
            await self.close()

    # -- HTTP 请求解析与路由 ---------------------------------------------

    async def _handle_tcp(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await asyncio.wait_for(self._read_http_head(reader), timeout=15.0)
            if head is None:
                return
            header_bytes, leftover = head
            try:
                method, target, _version, headers = self._parse_http_head(header_bytes)
            except ValueError as exc:
                await self._write_http_json(
                    writer, 400, {"ok": False, "error": "BAD_REQUEST", "message": str(exc)}
                )
                return
            split = urllib.parse.urlsplit(target)

            if headers.get("upgrade", "").strip().lower() == "websocket":
                if split.path != "/ws":
                    await self._write_http_json(
                        writer, 404, {"ok": False, "error": "NOT_FOUND", "message": "未知 WebSocket 路径"}
                    )
                    return
                await self._proxy_websocket(header_bytes, leftover, reader, writer)
                return

            content_length = 0
            raw_cl = headers.get("content-length", "").strip()
            if raw_cl:
                try:
                    content_length = int(raw_cl)
                except ValueError:
                    await self._write_http_json(
                        writer, 400, {"ok": False, "error": "BAD_REQUEST", "message": "Content-Length 非法"}
                    )
                    return
            if content_length < 0 or content_length > MAX_HTTP_BODY_BYTES:
                await self._write_http_json(
                    writer, 413, {"ok": False, "error": "PAYLOAD_TOO_LARGE", "message": "请求体过大"}
                )
                return
            body = leftover
            if len(body) < content_length:
                try:
                    body += await asyncio.wait_for(
                        reader.readexactly(content_length - len(body)), timeout=60.0
                    )
                except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                    await self._write_http_json(
                        writer, 400, {"ok": False, "error": "BAD_REQUEST", "message": "请求体不完整"}
                    )
                    return
            elif len(body) > content_length:
                body = body[:content_length]

            await self._handle_http(writer, method.upper(), split, headers, body)
        except asyncio.TimeoutError:
            pass
        except Exception as exc:  # pragma: no cover - 防御性兜底
            try:
                await self._write_http_json(
                    writer, 500, {"ok": False, "error": "INTERNAL_ERROR", "message": str(exc)}
                )
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _read_http_head(
        self, reader: asyncio.StreamReader
    ) -> tuple[bytes, bytes] | None:
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = await reader.read(4096)
            if not chunk:
                return None
            buf += chunk
            if len(buf) > MAX_HTTP_HEADER_BYTES:
                raise ValueError("HTTP 请求头过大")
        idx = buf.index(b"\r\n\r\n") + 4
        return buf[:idx], buf[idx:]

    @staticmethod
    def _parse_http_head(header_bytes: bytes) -> tuple[str, str, str, dict[str, str]]:
        text = header_bytes.decode("iso-8859-1")
        lines = text.split("\r\n")
        if not lines or not lines[0].strip():
            raise ValueError("空请求行")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            raise ValueError("非法请求行")
        method, target = parts[0], parts[1]
        version = parts[2] if len(parts) > 2 else "HTTP/1.1"
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                continue
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
        return method, target, version, headers

    async def _write_http_json(
        self, writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        reasons = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            413: "Payload Too Large",
            500: "Internal Server Error",
        }
        head = (
            f"HTTP/1.1 {status} {reasons.get(status, 'OK')}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
            "Cache-Control: no-store\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(head + body)
        await writer.drain()

    async def _proxy_websocket(
        self,
        header_bytes: bytes,
        leftover: bytes,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self._ws_port)
        except OSError:
            await self._write_http_json(
                client_writer, 503, {"ok": False, "error": "WS_UPSTREAM_UNAVAILABLE"}
            )
            return
        try:
            up_writer.write(header_bytes)
            if leftover:
                up_writer.write(leftover)
            await up_writer.drain()
        except Exception:
            up_writer.close()
            return

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except Exception:
                    pass

        t1 = asyncio.create_task(pipe(client_reader, up_writer))
        t2 = asyncio.create_task(pipe(up_reader, client_writer))
        done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            up_writer.close()
        except Exception:
            pass

    # -- HTTP 控制接口 ----------------------------------------------------

    def _check_token(self, token: str | None) -> bool:
        candidate = token or ""
        return hmac.compare_digest(candidate, self.token)

    def _request_token(self, parsed: urllib.parse.SplitResult, headers: dict[str, str]) -> str:
        qs = urllib.parse.parse_qs(parsed.query)
        token = headers.get("x-bridge-token") or headers.get("authorization") or ""
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token and qs.get("token"):
            token = qs["token"][0]
        return token

    async def _handle_http(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        parsed: urllib.parse.SplitResult,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        path = parsed.path

        token = self._request_token(parsed, headers)
        if not self._check_token(token):
            await self._write_http_json(
                writer,
                401,
                {"ok": False, "error": "UNAUTHORIZED", "message": "配对令牌缺失或无效"},
            )
            return

        if path == "/health" and method == "GET":
            await self._write_http_json(
                writer,
                200,
                {
                    "ok": True,
                    "service": "xyq-browser-bridge",
                    "version": SERVER_VERSION,
                    "time": _utc_now_iso(),
                    "allow_video_generation": self.allow_video_generation,
                },
            )
            return

        if path == "/status" and method == "GET":
            await self._write_http_json(writer, 200, self.build_status())
            return

        if path == "/dispatch":
            if method not in ("POST", "GET"):
                await self._write_http_json(
                    writer, 405, {"ok": False, "error": "METHOD_NOT_ALLOWED"}
                )
                return
            request_body: dict[str, Any] = {}
            if method == "POST" and body:
                try:
                    parsed_body = json.loads(body.decode("utf-8"))
                    if not isinstance(parsed_body, dict):
                        raise ValueError("JSON 顶层必须为对象")
                    request_body = parsed_body
                except (ValueError, UnicodeDecodeError) as exc:
                    await self._write_http_json(
                        writer,
                        400,
                        {"ok": False, "error": "INVALID_JSON", "message": str(exc)},
                    )
                    return
            elif method == "GET":
                qs = urllib.parse.parse_qs(parsed.query)
                request_body = {
                    "action": (qs.get("action") or [""])[0],
                    "payload": {},
                }
                if qs.get("payload"):
                    try:
                        request_body["payload"] = json.loads(qs["payload"][0])
                    except ValueError:
                        pass
            action = str(request_body.get("action") or "")
            payload = request_body.get("payload")
            if payload is None:
                payload = {}
            if not isinstance(payload, dict):
                await self._write_http_json(
                    writer,
                    400,
                    {"ok": False, "error": "INVALID_PAYLOAD", "message": "payload 必须为 JSON 对象"},
                )
                return
            timeout_seconds = request_body.get("timeout_seconds")
            result = await self.dispatch(action, payload, timeout_seconds=timeout_seconds)
            await self._write_http_json(writer, 200, result)
            return

        if path == "/dispatch/batch" and method == "POST":
            try:
                parsed_batch = json.loads(body.decode("utf-8")) if body else {}
                if not isinstance(parsed_batch, dict):
                    raise ValueError("JSON 顶层必须为对象")
            except (ValueError, UnicodeDecodeError) as exc:
                await self._write_http_json(
                    writer, 400, {"ok": False, "error": "INVALID_JSON", "message": str(exc)}
                )
                return
            tasks = parsed_batch.get("tasks")
            if not isinstance(tasks, list) or not tasks:
                await self._write_http_json(
                    writer, 400, {"ok": False, "error": "EMPTY_TASKS", "message": "tasks 必须为非空列表"}
                )
                return
            max_conc = int(parsed_batch.get("max_concurrency") or 2)
            auto_open = bool(parsed_batch.get("auto_open_tabs", True))
            close_extra = bool(parsed_batch.get("close_extra_tabs", False))
            timeout_sec = parsed_batch.get("timeout_seconds")
            batch_res = await self.dispatch_batch(
                tasks,
                max_concurrency=max_conc,
                auto_open_tabs=auto_open,
                close_extra_tabs=close_extra,
                timeout_seconds=timeout_sec,
            )
            await self._write_http_json(writer, 200, batch_res)
            return

        if path == "/stop":
            if method != "POST":
                await self._write_http_json(
                    writer, 405, {"ok": False, "error": "METHOD_NOT_ALLOWED"}
                )
                return
            resume = False
            if body:
                try:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, dict):
                        resume = bool(data.get("resume"))
                except (ValueError, UnicodeDecodeError):
                    resume = False
            if resume:
                resumed = await self.resume()
                await self._write_http_json(writer, 200, resumed)
                return
            result = await self.emergency_stop()
            await self._write_http_json(writer, 200, result)
            return

        if path == "/resume" and method == "POST":
            await self._write_http_json(writer, 200, await self.resume())
            return

        if path == "/session/reset" and method == "POST":
            self._image_requests_used = 0
            await self._write_http_json(
                writer, 200, {"ok": True, "image_requests_used": self._image_requests_used}
            )
            return

        await self._write_http_json(
            writer, 404, {"ok": False, "error": "NOT_FOUND", "message": f"未知路径: {path}"}
        )

    # -- WebSocket 握手鉴权与消息处理 ------------------------------------

    def _process_request(self, connection: Any, request: Any) -> Any:
        from websockets.datastructures import Headers  # type: ignore
        from websockets.http11 import Response  # type: ignore

        parsed = urllib.parse.urlsplit(request.path)
        if parsed.path != "/ws":
            body = json.dumps(
                {"ok": False, "error": "NOT_FOUND", "message": "未知 WebSocket 路径"},
                ensure_ascii=False,
            ).encode("utf-8")
            return Response(
                404,
                "Not Found",
                Headers(
                    [
                        ("Content-Type", "application/json; charset=utf-8"),
                        ("Content-Length", str(len(body))),
                    ]
                ),
                body,
            )
        qs = urllib.parse.parse_qs(parsed.query)
        token = request.headers.get("X-Bridge-Token", "") or ""
        if not token and qs.get("token"):
            token = qs["token"][0]
        if not self._check_token(token):
            body = json.dumps(
                {"ok": False, "error": "UNAUTHORIZED", "message": "配对令牌缺失或无效"},
                ensure_ascii=False,
            ).encode("utf-8")
            return Response(
                401,
                "Unauthorized",
                Headers(
                    [
                        ("Content-Type", "application/json; charset=utf-8"),
                        ("Content-Length", str(len(body))),
                    ]
                ),
                body,
            )
        return None

    async def _send_json(self, ws: Any, payload: dict[str, Any]) -> None:
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False, default=str))
        except Exception:
            pass

    async def _ws_handler(self, ws: Any) -> None:
        info: dict[str, Any] = {
            "ws": ws,
            "extension_version": "",
            "tab_url": "",
            "logged_in": False,
            "tab_id": None,
            "connected_at": _utc_now_iso(),
            "hello_received": False,
        }
        self._clients[ws] = info
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "")
                if mtype == "hello":
                    info["extension_version"] = str(msg.get("extension_version") or "")
                    info["tab_url"] = str(msg.get("tab_url") or "")
                    info["logged_in"] = bool(msg.get("logged_in"))
                    info["tab_id"] = msg.get("tab_id")
                    info["tabs"] = msg.get("tabs") or []
                    info["credits"] = msg.get("credits")
                    info["hello_received"] = True
                    await self._send_json(
                        ws,
                        {
                            "type": "hello_ack",
                            "ok": True,
                            "server_version": SERVER_VERSION,
                            "allow_video_generation": self.allow_video_generation,
                            "max_image_requests_per_session": self.max_image_requests_per_session,
                            "emergency_stopped": self._emergency_stopped,
                        },
                    )
                elif mtype in ("result", "command_result"):
                    request_id = str(msg.get("request_id") or "")
                    owner = self._pending_owner.get(request_id)
                    fut = self._pending.get(request_id)
                    if owner is ws and fut is not None and not fut.done():
                        fut.set_result(msg)
                elif mtype == "status":
                    info["tab_url"] = str(msg.get("tab_url") or info["tab_url"])
                    info["logged_in"] = bool(msg.get("logged_in", info["logged_in"]))
                    info["tab_id"] = msg.get("tab_id", info["tab_id"])
                elif mtype == "ping":
                    await self._send_json(ws, {"type": "pong", "time": _utc_now_iso()})
                elif mtype == "event":
                    self._record_event(str(msg.get("event") or "extension_event"), msg.get("data"))
        except Exception:
            pass
        finally:
            self._clients.pop(ws, None)
            for request_id, owner in list(self._pending_owner.items()):
                if owner is ws:
                    fut = self._pending.pop(request_id, None)
                    self._pending_owner.pop(request_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(
                            {
                                "ok": False,
                                "error": "EXTENSION_DISCONNECTED",
                                "message": "扩展连接已断开",
                            }
                        )

    # -- 指令调度与安全红线 ----------------------------------------------

    @property
    def image_requests_used(self) -> int:
        return self._image_requests_used

    @property
    def emergency_stopped(self) -> bool:
        return self._emergency_stopped

    def _select_client(self) -> Any:
        candidates = [info for info in self._clients.values()]
        if not candidates:
            return None
        xyq = [
            info
            for info in candidates
            if "xiaoyunque.com" in str(info.get("tab_url") or "").lower()
        ]
        chosen = (xyq or candidates)[-1]
        return chosen.get("ws")

    def build_status(self) -> dict[str, Any]:
        clients = []
        for info in self._clients.values():
            clients.append(
                {
                    "extension_version": info.get("extension_version", ""),
                    "tab_url": info.get("tab_url", ""),
                    "logged_in": bool(info.get("logged_in")),
                    "tab_id": info.get("tab_id"),
                    "tabs": info.get("tabs") or [],
                    "credits": info.get("credits"),
                    "connected_at": info.get("connected_at"),
                    "hello_received": bool(info.get("hello_received")),
                }
            )
        return {
            "ok": True,
            "service": "xyq-browser-bridge",
            "version": SERVER_VERSION,
            "connected": bool(self._clients),
            "client_count": len(self._clients),
            "extension": clients[-1] if clients else None,
            "clients": clients,
            "session": {
                "image_requests_used": self._image_requests_used,
                "max_image_requests_per_session": self.max_image_requests_per_session,
                "allow_video_generation": self.allow_video_generation,
                "emergency_stopped": self._emergency_stopped,
                "command_timeout_seconds": self.command_timeout_seconds,
            },
            "pending_count": len(self._pending),
            "recent_tasks": self._recent_tasks[-20:],
        }

    def _record_task(self, record: dict[str, Any]) -> None:
        self._recent_tasks.append(record)
        if len(self._recent_tasks) > 50:
            self._recent_tasks = self._recent_tasks[-50:]

    def _record_event(self, event: str, data: Any = None) -> None:
        self._record_task(
            {
                "kind": "event",
                "event": event,
                "data": data,
                "time": _utc_now_iso(),
            }
        )

    async def dispatch(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        action = str(action or "").strip()
        payload = payload if isinstance(payload, dict) else {}
        started = time.monotonic()
        now = _utc_now_iso()

        # 红线 1：彻底禁止视频生成
        if not self.allow_video_generation and is_video_request(action, payload):
            result = {
                "ok": False,
                "action": action,
                "error": "VIDEO_GENERATION_BLOCKED",
                "message": "安全红线：本 Bridge 默认彻底禁止任何视频生成/视频偏好指令",
            }
            self._record_task(
                {
                    "request_id": None,
                    "action": action,
                    "ok": False,
                    "error": "VIDEO_GENERATION_BLOCKED",
                    "time": now,
                    "elapsed_ms": 0,
                }
            )
            return result

        if self._emergency_stopped:
            return {
                "ok": False,
                "action": action,
                "error": "EMERGENCY_STOPPED",
                "message": "紧急停止已触发，请先恢复（POST /stop {\"resume\": true} 或 /resume）",
            }

        if action not in SUPPORTED_ACTIONS:
            return {
                "ok": False,
                "action": action,
                "error": "UNSUPPORTED_ACTION",
                "message": f"不支持的指令: {action or '(空)'}",
            }

        # 红线 2：单会话生图预算上限
        if action == "generate_image":
            if self._image_requests_used >= self.max_image_requests_per_session:
                result = {
                    "ok": False,
                    "action": action,
                    "error": "IMAGE_BUDGET_EXCEEDED",
                    "message": (
                        f"已达单会话生图上限 {self.max_image_requests_per_session} 次，拒绝继续提交"
                    ),
                    "session": {
                        "image_requests_used": self._image_requests_used,
                        "max_image_requests_per_session": self.max_image_requests_per_session,
                    },
                }
                self._record_task(
                    {
                        "request_id": None,
                        "action": action,
                        "ok": False,
                        "error": "IMAGE_BUDGET_EXCEEDED",
                        "time": now,
                        "elapsed_ms": 0,
                    }
                )
                return result

        ws = self._select_client()
        if ws is None:
            result = {
                "ok": False,
                "action": action,
                "error": "NO_EXTENSION_CONNECTED",
                "message": "没有已连接的 Chrome 扩展，请先加载 extension/ 并配置配对令牌",
            }
            self._record_task(
                {
                    "request_id": None,
                    "action": action,
                    "ok": False,
                    "error": "NO_EXTENSION_CONNECTED",
                    "time": now,
                    "elapsed_ms": 0,
                }
            )
            return result

        if action == "download_assets":
            url_err = _validate_download_urls(payload.get("urls"))
            if url_err:
                return {
                    "ok": False,
                    "request_id": None,
                    "action": action,
                    "error": "INVALID_ASSET_URL",
                    "message": url_err,
                }

        try:
            timeout = float(timeout_seconds) if timeout_seconds is not None else self.command_timeout_seconds
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("timeout_seconds 必须为正数")
            timeout = min(timeout, 600.0)
        except (TypeError, ValueError) as exc:
            return {
                "ok": False,
                "request_id": None,
                "action": action,
                "error": "INVALID_TIMEOUT",
                "message": f"无效的 timeout_seconds: {exc}",
            }

        request_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[request_id] = fut
        self._pending_owner[request_id] = ws
        if action == "generate_image":
            self._image_requests_used += 1

        command = {
            "type": "command",
            "request_id": request_id,
            "action": action,
            "payload": payload,
        }
        try:
            await ws.send(json.dumps(command, ensure_ascii=False, default=str))
            response = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            self._pending_owner.pop(request_id, None)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            result = {
                "ok": False,
                "request_id": request_id,
                "action": action,
                "error": "COMMAND_TIMEOUT",
                "message": f"扩展在 {timeout:.0f}s 内未响应",
            }
            self._record_task(
                {
                    "request_id": request_id,
                    "action": action,
                    "ok": False,
                    "error": "COMMAND_TIMEOUT",
                    "time": now,
                    "elapsed_ms": elapsed_ms,
                }
            )
            return result
        except Exception as exc:
            self._pending.pop(request_id, None)
            self._pending_owner.pop(request_id, None)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            result = {
                "ok": False,
                "request_id": request_id,
                "action": action,
                "error": "COMMAND_SEND_FAILED",
                "message": str(exc),
            }
            self._record_task(
                {
                    "request_id": request_id,
                    "action": action,
                    "ok": False,
                    "error": "COMMAND_SEND_FAILED",
                    "time": now,
                    "elapsed_ms": elapsed_ms,
                }
            )
            return result
        finally:
            self._pending.pop(request_id, None)
            self._pending_owner.pop(request_id, None)

        elapsed_ms = int((time.monotonic() - started) * 1000)
        ok = bool(response.get("ok"))
        result: dict[str, Any] = {
            "ok": ok,
            "request_id": request_id,
            "action": action,
            "elapsed_ms": elapsed_ms,
        }
        if ok:
            result["result"] = response.get("result", {})
        else:
            result["error"] = str(response.get("error") or "EXTENSION_ERROR")
            if response.get("message"):
                result["message"] = str(response.get("message"))
            if response.get("detail") is not None:
                result["detail"] = response.get("detail")
        self._record_task(
            {
                "request_id": request_id,
                "action": action,
                "ok": ok,
                "error": result.get("error"),
                "prompt": str(payload.get("prompt") or "")[:120],
                "time": now,
                "elapsed_ms": elapsed_ms,
            }
        )
        return result

    async def emergency_stop(self) -> dict[str, Any]:
        """全局紧急停止：广播 emergency_stop、取消所有挂起指令并锁定调度。"""
        self._emergency_stopped = True
        stop_message = {
            "type": "emergency_stop",
            "request_id": f"stop-{uuid.uuid4().hex[:8]}",
            "action": "emergency_stop",
            "payload": {"reason": "user_emergency_stop"},
        }
        pushed = 0
        for info in list(self._clients.values()):
            ws = info.get("ws")
            if ws is not None:
                await self._send_json(ws, stop_message)
                pushed += 1
        cancelled = 0
        for request_id, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_result(
                    {
                        "ok": False,
                        "error": "EMERGENCY_STOPPED",
                        "message": "全局紧急停止已触发",
                    }
                )
                cancelled += 1
        self._record_task(
            {
                "kind": "emergency_stop",
                "time": _utc_now_iso(),
                "pushed_to_extensions": pushed,
                "cancelled_pending": cancelled,
            }
        )
        return {
            "ok": True,
            "stopped": True,
            "emergency_stopped": True,
            "pushed_to_extensions": pushed,
            "cancelled_pending": cancelled,
        }

    async def resume(self) -> dict[str, Any]:
        """解除紧急停止锁定，并通知扩展恢复受理指令。"""
        self._emergency_stopped = False
        for info in list(self._clients.values()):
            ws = info.get("ws")
            if ws is not None:
                await self._send_json(ws, {"type": "resume"})
        return {"ok": True, "stopped": False, "emergency_stopped": False}

    async def dispatch_batch(
        self,
        tasks: list[dict[str, Any]],
        max_concurrency: int = 2,
        auto_open_tabs: bool = True,
        close_extra_tabs: bool = False,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """多标签页并发批量调度：为每个并发槽分配独立 tab_id，避免单标签阻塞。"""
        started = time.monotonic()
        concurrency = max(1, min(int(max_concurrency or 1), len(tasks), 5))
        if self._emergency_stopped:
            return {
                "ok": False,
                "error": "EMERGENCY_STOPPED",
                "message": "紧急停止已触发，无法执行批量任务",
                "results": [],
            }
        # 预先校验视频红线
        for idx, item in enumerate(tasks):
            act = str(item.get("action") or "generate_image")
            pl = dict(item.get("payload") or item)
            if not self.allow_video_generation and is_video_request(act, pl):
                return {
                    "ok": False,
                    "error": "VIDEO_GENERATION_BLOCKED",
                    "message": f"批量任务第 {idx + 1} 项触碰视频生成红线，已整体拦截",
                    "results": [],
                }

        tab_pool: list[int] = []
        opened_tabs: list[int] = []
        listed = await self.dispatch("list_tabs", {}, timeout_seconds=15.0)
        if listed.get("ok"):
            for t in (listed.get("result") or {}).get("tabs", []) or []:
                tid = t.get("id")
                if tid is not None:
                    tab_pool.append(int(tid))

        if auto_open_tabs and len(tab_pool) < concurrency:
            need = concurrency - len(tab_pool)
            for _ in range(need):
                opened = await self.dispatch(
                    "open_tab",
                    {"url": "https://www.xiaoyunque.com/home", "active": False, "wait": True},
                    timeout_seconds=25.0,
                )
                if opened.get("ok"):
                    tid = (opened.get("result") or {}).get("tab_id")
                    if tid is not None:
                        tab_pool.append(int(tid))
                        opened_tabs.append(int(tid))

        if not tab_pool:
            return {
                "ok": False,
                "error": "NO_XYQ_TAB",
                "message": "未能获取任何可用的小云雀标签页",
                "results": [],
            }

        queue: asyncio.Queue[int] = asyncio.Queue()
        for tid in tab_pool[:concurrency]:
            queue.put_nowait(tid)

        results: list[dict[str, Any]] = [{} for _ in range(len(tasks))]

        async def _run_one(idx: int, task_spec: dict[str, Any]) -> None:
            tid = await queue.get()
            try:
                act = str(task_spec.get("action") or "generate_image")
                raw_pl = task_spec.get("payload")
                pl = dict(raw_pl) if isinstance(raw_pl, dict) else {
                    k: v for k, v in task_spec.items() if k not in ("action", "out_dir", "name")
                }
                pl["tab_id"] = tid
                pl.setdefault("focus", False)
                res = await self.dispatch(act, pl, timeout_seconds=timeout_seconds)
                out_dir = task_spec.get("out_dir")
                if res.get("ok") and out_dir:
                    assets = (res.get("result") or {}).get("assets") or []
                    if assets:
                        res["delivery"] = save_bridge_assets(assets, out_dir)
                        # 避免响应体过大，落盘后移除原始 base64
                        for a in assets:
                            if isinstance(a, dict):
                                a.pop("base64", None)
                res["task_index"] = idx
                res["tab_id"] = tid
                if task_spec.get("name"):
                    res["name"] = task_spec["name"]
                results[idx] = res
            finally:
                queue.put_nowait(tid)

        try:
            await asyncio.gather(*(_run_one(i, t) for i, t in enumerate(tasks)))
        finally:
            if close_extra_tabs and opened_tabs:
                for tid in opened_tabs:
                    try:
                        await self.dispatch("close_tab", {"tab_id": tid}, timeout_seconds=10.0)
                    except Exception:
                        pass

        succeeded = sum(1 for r in results if r.get("ok"))
        return {
            "ok": succeeded == len(tasks),
            "total": len(tasks),
            "succeeded": succeeded,
            "failed": len(tasks) - succeeded,
            "concurrency": min(concurrency, len(tab_pool)),
            "tabs_used": tab_pool[:concurrency],
            "opened_tabs": opened_tabs,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "results": results,
        }


# ---------------------------------------------------------------------------
# 同步客户端（供 run.py 使用）
# ---------------------------------------------------------------------------


class BridgeClient:
    """使用标准库 urllib.request 调用本地 Bridge 控制接口的同步客户端。"""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        token: str = "",
        timeout: float = 30.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.token = token
        self.timeout = float(timeout)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = self.base_url + path
        data = None
        headers = {"X-Bridge-Token": self.token, "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    parsed.setdefault("http_status", exc.code)
                    return parsed
            except Exception:
                pass
            return {
                "ok": False,
                "error": "HTTP_ERROR",
                "http_status": exc.code,
                "message": str(exc),
            }
        except urllib.error.URLError as exc:
            return {
                "ok": False,
                "error": "BRIDGE_UNREACHABLE",
                "message": f"无法连接本地 Bridge {self.base_url}: {exc.reason}",
            }
        except Exception as exc:
            return {"ok": False, "error": "BRIDGE_CLIENT_ERROR", "message": str(exc)}

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/status")

    def dispatch(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"action": action, "payload": payload or {}}
        if timeout_seconds is not None:
            body["timeout_seconds"] = timeout_seconds
        http_timeout = (float(timeout_seconds) if timeout_seconds else 180.0) + 30.0
        return self._request("POST", "/dispatch", body=body, timeout=http_timeout)

    def stop(self) -> dict[str, Any]:
        return self._request("POST", "/stop", body={})

    def resume(self) -> dict[str, Any]:
        return self._request("POST", "/resume", body={})

    def dispatch_batch(
        self,
        tasks: list[dict[str, Any]],
        max_concurrency: int = 2,
        auto_open_tabs: bool = True,
        close_extra_tabs: bool = False,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "tasks": tasks,
            "max_concurrency": max_concurrency,
            "auto_open_tabs": auto_open_tabs,
            "close_extra_tabs": close_extra_tabs,
        }
        if timeout_seconds is not None:
            body["timeout_seconds"] = timeout_seconds
        http_timeout = (float(timeout_seconds) if timeout_seconds else 180.0) * max(1, len(tasks)) + 60.0
        return self._request("POST", "/dispatch/batch", body=body, timeout=min(http_timeout, 900.0))

    def list_tabs(self, include_all: bool = False) -> dict[str, Any]:
        return self.dispatch("list_tabs", {"all": include_all}, timeout_seconds=15.0)

    def open_tab(self, url: str = "https://www.xiaoyunque.com/home", active: bool = True) -> dict[str, Any]:
        return self.dispatch("open_tab", {"url": url, "active": active, "wait": True}, timeout_seconds=25.0)

    def switch_tab(self, tab_id: int) -> dict[str, Any]:
        return self.dispatch("switch_tab", {"tab_id": int(tab_id)}, timeout_seconds=15.0)

    def close_tab(self, tab_id: int) -> dict[str, Any]:
        return self.dispatch("close_tab", {"tab_id": int(tab_id)}, timeout_seconds=15.0)

    def reload_tab(self, tab_id: int | None = None) -> dict[str, Any]:
        pl = {"tab_id": int(tab_id)} if tab_id is not None else {}
        return self.dispatch("reload_tab", pl, timeout_seconds=25.0)

    def navigate_tab(self, url: str, tab_id: int | None = None) -> dict[str, Any]:
        pl: dict[str, Any] = {"url": url, "wait": True}
        if tab_id is not None:
            pl["tab_id"] = int(tab_id)
        return self.dispatch("navigate_tab", pl, timeout_seconds=25.0)

    def get_credits(self, tab_id: int | None = None) -> dict[str, Any]:
        pl = {"tab_id": int(tab_id)} if tab_id is not None else {}
        return self.dispatch("get_credits", pl, timeout_seconds=15.0)

    def get_progress(self, tab_id: int | None = None) -> dict[str, Any]:
        pl = {"tab_id": int(tab_id)} if tab_id is not None else {}
        return self.dispatch("get_progress", pl, timeout_seconds=15.0)

    def discover_models_and_pricing(
        self, tab_id: int | None = None, probe_prices: bool = False
    ) -> dict[str, Any]:
        pl: dict[str, Any] = {"probe_prices": bool(probe_prices)}
        if tab_id is not None:
            pl["tab_id"] = int(tab_id)
        return self.dispatch(
            "discover_models_and_pricing",
            pl,
            timeout_seconds=150.0 if probe_prices else 60.0,
        )

    def inspect_task_center(self, tab_id: int | None = None) -> dict[str, Any]:
        pl = {"tab_id": int(tab_id)} if tab_id is not None else {}
        return self.dispatch("inspect_task_center", pl, timeout_seconds=20.0)

    def select_mode(self, mode: str, tab_id: int | None = None) -> dict[str, Any]:
        pl: dict[str, Any] = {"mode": mode}
        if tab_id is not None:
            pl["tab_id"] = int(tab_id)
        return self.dispatch("select_mode", pl, timeout_seconds=20.0)

    def select_model(
        self,
        model: str = "",
        ratio: str = "",
        resolution: str = "",
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        pl: dict[str, Any] = {"model": model, "ratio": ratio, "resolution": resolution}
        if tab_id is not None:
            pl["tab_id"] = int(tab_id)
        return self.dispatch("select_model", pl, timeout_seconds=20.0)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:  # pragma: no cover
    parser = argparse.ArgumentParser(description="xyq browser bridge")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args(argv)
