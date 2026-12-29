"""PyInstaller 打包脚本：将本地 Bridge 后端打包为独立可执行的 XYQ-Bridge-Server.exe。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
LAUNCHER_SCRIPT = ROOT_DIR / "scripts" / "xyq_bridge_launcher.py"
DEFAULT_DIST_DIR = ROOT_DIR / "dist"
DEFAULT_BUILD_DIR = ROOT_DIR / "build" / "pyinstaller_bridge"


def build_pyinstaller_command(
    *,
    name: str = "XYQ-Bridge-Server",
    dist_dir: Path = DEFAULT_DIST_DIR,
    work_dir: Path = DEFAULT_BUILD_DIR,
    onefile: bool = True,
    clean: bool = True,
) -> list[str]:
    sep = ";" if os.name == "nt" else ":"
    pricing_json = ROOT_DIR / "config" / "xyq_models_pricing.json"
    config_yaml = ROOT_DIR / "config.yaml"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--console",
        "--name",
        name,
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(work_dir),
        "--paths",
        str(ROOT_DIR),
        "--hidden-import",
        "websockets",
        "--hidden-import",
        "websockets.asyncio.server",
        "--hidden-import",
        "websockets.asyncio.client",
        "--hidden-import",
        "yaml",
        "--hidden-import",
        "core.browser_bridge",
        "--hidden-import",
        "core.credit_estimator",
        "--hidden-import",
        "core.schemas",
    ]
    if onefile:
        cmd.append("--onefile")
    if clean:
        cmd.append("--clean")
    if pricing_json.exists():
        cmd.extend(["--add-data", f"{pricing_json}{sep}config"])
    if config_yaml.exists():
        cmd.extend(["--add-data", f"{config_yaml}{sep}."])
    cmd.append(str(LAUNCHER_SCRIPT))
    return cmd


def pack_bridge_exe(
    *,
    name: str = "XYQ-Bridge-Server",
    dist_dir: str | Path | None = None,
    dry_run: bool = False,
    onefile: bool = True,
    clean: bool = True,
) -> dict[str, Any]:
    if not LAUNCHER_SCRIPT.exists():
        raise FileNotFoundError(f"未找到启动脚本: {LAUNCHER_SCRIPT}")

    out_dist = Path(dist_dir).resolve() if dist_dir else DEFAULT_DIST_DIR
    cmd = build_pyinstaller_command(
        name=name,
        dist_dir=out_dist,
        work_dir=DEFAULT_BUILD_DIR,
        onefile=onefile,
        clean=clean,
    )
    exe_ext = ".exe" if os.name == "nt" else ""
    expected_exe = out_dist / f"{name}{exe_ext}" if onefile else (out_dist / name / f"{name}{exe_ext}")

    # 检查 PyInstaller 是否可用
    pyinstaller_available = False
    try:
        chk = subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        pyinstaller_available = chk.returncode == 0
        pyinstaller_version = (chk.stdout or "").strip()
    except Exception:
        pyinstaller_version = ""

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "pyinstaller_available": pyinstaller_available,
            "pyinstaller_version": pyinstaller_version,
            "command": cmd,
            "expected_output": str(expected_exe),
        }

    if not pyinstaller_available:
        return {
            "ok": False,
            "dry_run": False,
            "pyinstaller_available": False,
            "error": "pyinstaller_not_installed",
            "message": "未检测到 PyInstaller，请先执行: pip install pyinstaller",
            "command": cmd,
            "expected_output": str(expected_exe),
        }

    out_dist.mkdir(parents=True, exist_ok=True)
    DEFAULT_BUILD_DIR.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "dry_run": False,
            "pyinstaller_available": True,
            "error": "pyinstaller_failed",
            "returncode": proc.returncode,
            "stderr_tail": (proc.stderr or "")[-1200:],
            "stdout_tail": (proc.stdout or "")[-800:],
            "command": cmd,
        }

    # 同步复制 config.yaml 到 dist/ 方便独立双击运行
    cfg_src = ROOT_DIR / "config.yaml"
    if cfg_src.exists() and not (out_dist / "config.yaml").exists():
        shutil.copy2(cfg_src, out_dist / "config.yaml")

    return {
        "ok": expected_exe.exists(),
        "dry_run": False,
        "pyinstaller_available": True,
        "pyinstaller_version": pyinstaller_version,
        "output_path": str(expected_exe),
        "size_bytes": expected_exe.stat().st_size if expected_exe.exists() else 0,
        "command": cmd,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包 XYQ-Bridge-Server.exe")
    parser.add_argument("--name", default="XYQ-Bridge-Server", help="输出可执行文件名")
    parser.add_argument("--dist-dir", default=None, help="输出目录（默认 dist/）")
    parser.add_argument("--dry-run", action="store_true", help="仅检查环境与打印命令，不实际打包")
    parser.add_argument("--onedir", action="store_true", help="使用 onedir 目录模式而非 onefile 单文件")
    args = parser.parse_args(argv)

    res = pack_bridge_exe(
        name=args.name,
        dist_dir=args.dist_dir,
        dry_run=args.dry_run,
        onefile=not args.onedir,
    )
    if res.get("ok"):
        if res.get("dry_run"):
            print("[DRY-RUN] PyInstaller 可用:", res.get("pyinstaller_available"), res.get("pyinstaller_version", ""))
            print("命令:", " ".join(res["command"]))
            print("预计产物:", res["expected_output"])
        else:
            mb = (res.get("size_bytes") or 0) / (1024 * 1024)
            print(f"[OK] 打包完成: {res['output_path']} ({mb:.2f} MB)")
        return 0
    print(f"[ERROR] {res.get('error')}: {res.get('message') or res.get('stderr_tail', '')}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
