"""小云雀浏览器 Bridge 独立后端启动器 (可打包为 XYQ-Bridge-Server.exe).

特性：
- 仅监听本机回环 127.0.0.1:18765，支持自动生成/读取 32 位配对令牌。
- 支持 ``--copy-token`` 一键复制令牌到剪贴板，方便在 Edge/Chrome 插件弹窗直接粘贴配对。
- 支持 ``--open-site`` 自动打开小云雀网页端。
- 支持 PyInstaller 打包运行（自动定位 exe 同级目录或项目根目录下的 config.yaml / workspace）。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import webbrowser
from pathlib import Path


def _resolve_root() -> Path:
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        # 若在 dist/ 下，尝试向上找 config.yaml；否则直接使用 exe 同级目录
        if (exe_dir / "config.yaml").exists():
            return exe_dir
        if (exe_dir.parent / "config.yaml").exists():
            return exe_dir.parent
        return exe_dir
    return Path(__file__).resolve().parent.parent


ROOT_DIR = _resolve_root()
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.browser_bridge import (  # noqa: E402
    SERVER_VERSION,
    BrowserBridgeServer,
    get_or_create_token,
    resolve_bridge_config,
)
from core.schemas import load_config  # noqa: E402


def _copy_to_clipboard(text: str) -> bool:
    try:
        if os.name == "nt":
            subprocess.run(
                ["clip"],
                input=text.encode("utf-8"),
                check=True,
                timeout=5,
            )
            return True
    except Exception:
        return False
    return False


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="XYQ-Bridge-Server",
        description="小云雀本地浏览器 Bridge 中继服务 v2.0（独立后端）",
    )
    p.add_argument("--host", default=None, help="监听地址（仅限本机回环，默认 127.0.0.1）")
    p.add_argument("--port", type=int, default=None, help="监听端口（默认 18765）")
    p.add_argument("--config", default=str(ROOT_DIR / "config.yaml"), help="config.yaml 路径")
    p.add_argument("--copy-token", action="store_true", help="启动时自动复制配对令牌到系统剪贴板")
    p.add_argument("--open-site", action="store_true", help="启动时自动在浏览器打开 www.xiaoyunque.com")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass

    args = build_parser().parse_args(argv)
    cfg_path = Path(args.config)
    config = load_config(str(cfg_path)) if cfg_path.exists() else {}
    bcfg = resolve_bridge_config(config, ROOT_DIR)

    host = args.host or bcfg["host"]
    port = args.port if args.port is not None else bcfg["port"]
    token = get_or_create_token(bcfg["token_file"])

    copied = _copy_to_clipboard(token) if args.copy_token else False
    if args.open_site:
        try:
            webbrowser.open("https://www.xiaoyunque.com/home?tab_name=home")
        except Exception:
            pass

    server = BrowserBridgeServer(
        host=host,
        port=port,
        token=token,
        token_path=bcfg["token_file"],
        allow_video_generation=bcfg["allow_video_generation"],
        max_image_requests_per_session=bcfg["max_image_requests_per_session"],
        command_timeout_seconds=bcfg["command_timeout_seconds"],
    )

    print("============================================================")
    print(f"  XYQ-Bridge-Server v{SERVER_VERSION}（小云雀浏览器中继后端）")
    print("============================================================")
    print(f"监听地址   : http://{host}:{port}  (仅本机回环)")
    print(f"WebSocket  : ws://{host}:{port}/ws")
    print(f"配对令牌   : {token}" + ("  [已复制到剪贴板]" if copied else ""))
    print(f"令牌文件   : {bcfg['token_file']}")
    print(
        f"安全策略   : 视频生成={'允许(非默认!)' if bcfg['allow_video_generation'] else '彻底禁止(硬锁)'} | "
        f"单会话生图上限={bcfg['max_image_requests_per_session']}"
    )
    print("------------------------------------------------------------")
    print("配对方式：打开 Edge/Chrome 的「小云雀中继插件」弹窗，粘贴配对令牌点击保存即可。")
    print("按 Ctrl+C 停止服务。")
    print("============================================================")

    try:
        asyncio.run(server.serve_forever())
    except KeyboardInterrupt:
        print("\n[XYQ-Bridge-Server] 服务已优雅停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
