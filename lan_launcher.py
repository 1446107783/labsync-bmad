"""
LabSync LAN Hub Launcher (One-click multi-host LAN access).
Auto-detects LAN IPv4, finds an available port (default 8000), binds 0.0.0.0,
prints shareable LAN URL + Swagger API docs URL, and opens the browser.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

try:
    import uvicorn
except ImportError:
    import subprocess
    print("[LabSync] 首次运行，正在安装 Python 依赖...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])
    import uvicorn


def _is_real_lan_ip(ip: str) -> bool:
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        return False
    # Skip Clash/Mihomo/v2rayN TUN fake-IP virtual adapters (198.18.0.0/15)
    if ip.startswith("198.18.") or ip.startswith("198.19."):
        return False
    return True


def detect_lan_ip() -> str:
    """Detect real Wi-Fi/Ethernet LAN IPv4 address, skipping proxy TUN virtual adapters."""
    candidates = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if _is_real_lan_ip(ip) and ip not in candidates:
                candidates.append(ip)
    except Exception:
        pass
    for prefix in ("192.168.", "10.", "172."):
        for ip in candidates:
            if ip.startswith(prefix):
                return ip
    if candidates:
        return candidates[0]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if _is_real_lan_ip(ip):
                return ip
        finally:
            s.close()
    except Exception:
        pass
    return "127.0.0.1"


def find_free_port(preferred: int = 8000) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    return preferred


def main() -> None:
    root_dir = Path(__file__).resolve().parent
    os.chdir(root_dir)
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))

    lan_ip = detect_lan_ip()
    port = int(os.environ.get("LABSYNC_PORT", find_free_port(8000)))
    os.environ["LABSYNC_LAN_IP"] = lan_ip
    os.environ["LABSYNC_PORT"] = str(port)

    lan_url = f"http://{lan_ip}:{port}"
    local_url = f"http://127.0.0.1:{port}"

    print("=" * 64)
    print("  LabSync 局域网协同调度平台已启动（支持多主机实时同步）")
    print("=" * 64)
    print(f"  本机访问地址 : {local_url}")
    print(f"  局域网共享地址: {lan_url}   <-- 发给同局域网电脑/手机浏览器打开")
    print(f"  REST 接口文档 : {lan_url}/docs")
    print(f"  WebSocket 地址: ws://{lan_ip}:{port}/ws")
    print("-" * 64)
    print("  提示：如 Windows 防火墙弹窗，请勾选「专用/公用网络」并点允许。")
    print("  按 Ctrl + C 可随时停止服务。")
    print("=" * 64)

    def _open_browser() -> None:
        time.sleep(1.2)
        try:
            webbrowser.open(local_url)
        except Exception:
            pass

    threading.Thread(target=_open_browser, daemon=True).start()
    uvicorn.run("src.backend.main:app", host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    main()
