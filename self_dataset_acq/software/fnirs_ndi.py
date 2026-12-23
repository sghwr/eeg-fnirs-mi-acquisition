#!/usr/bin/env python3
"""慧创 NirScan NDI（固定默认 TCP 5566）共用加载与自动连接模块。

设计原则：
1. 程序启动即自动连接 TCP 5566，无需每次手动传 --ip / --port；
2. 优先直连「上次成功 IP → device_config.json 默认 IP」，不发多余原始 TCP 探测，
   完全保护 NirScan 服务端单连接槽位；
3. 若已知 IP 均不可达（如路由器 DHCP 重分配了 IP），自动并行扫描本机局域网 /24 网段的
   5566 端口，发现后稍等槽位释放再由 NDI 直连，并将新 IP 缓存到 git 忽略的
   data/self_collected/last_fnirs_endpoint.json，下次启动秒连。
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import ipaddress
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable


SOFTWARE_DIR = Path(__file__).resolve().parent
REPO_ROOT = SOFTWARE_DIR.parents[1]
CONFIG_PATH = SOFTWARE_DIR / "device_config.json"
CACHE_PATH = REPO_ROOT / "data" / "self_collected" / "last_fnirs_endpoint.json"

DEFAULT_FNIRS_IP = "192.168.3.79"
DEFAULT_FNIRS_PORT = 5566

DEFAULT_DLL_CANDIDATES = [
    REPO_ROOT / "data" / "self_collected" / "vendor" / "ndi_v1.3.2" / "DLL",
    Path(r"E:\tmp\Neurofeedback (2)(1)\Neurofeedback\process\NDI Package V1.3.2\NDI\DLL"),
    REPO_ROOT / "data" / "self_collected" / "vendor" / "ndi_v1.4.1" / "DLL",
    Path(r"E:\tmp\Neurofeedback (2)(1)\Neurofeedback\process\NDI Package V1.4.1\NDI\DLL"),
]


def load_device_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "fnirs": {
            "default_ip": DEFAULT_FNIRS_IP,
            "port": DEFAULT_FNIRS_PORT,
            "auto_connect_on_start": True,
            "auto_discover_subnet": True,
            "connect_timeout_s": 3.5,
            "discover_timeout_s": 0.35,
            "wait_connect_sec": 20.0,
            "wait_stream_sec": 180.0,
            "ndi_version_preference": "1.3.2",
            "saturation_threshold": 1799.0,
        },
        "eeg": {
            "stream_type": "EEG",
            "stream_name": None,
            "connect_timeout_s": 8.0,
            "wait_eeg_sec": 120.0,
            "record_all_channels": True,
            "high_amp_warn_uv": 250.0,
        },
    }
    if CONFIG_PATH.is_file():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if k in cfg and isinstance(cfg[k], dict) and isinstance(v, dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
        except Exception:
            pass
    return cfg


def decode_ndi_mark(raw: float | int) -> int:
    """解码 NirScan V1.2.5 + NDI V1.3.2 实时帧的高字节 mark 字段（code << 8）。"""
    v = int(round(float(raw)))
    if v >= 256 and (v & 0xFF) == 0:
        return v >> 8
    return v


def load_last_fnirs_endpoint() -> dict[str, Any] | None:
    if not CACHE_PATH.is_file():
        return None
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("ip"):
            return data
    except Exception:
        pass
    return None


def save_last_fnirs_endpoint(ip: str, port: int) -> None:
    if ip in ("127.0.0.1", "localhost"):
        return
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ip": ip,
            "port": int(port),
            "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        CACHE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def resolve_dll_dir(explicit_dir: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit_dir:
        candidates.append(Path(explicit_dir))
    env_dir = os.environ.get("NIRSCAN_NDI_DLL_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend(DEFAULT_DLL_CANDIDATES)
    for d in candidates:
        if (d / "NDILib.dll").is_file():
            return d
    searched = "\n  - ".join(str(p) for p in candidates)
    raise FileNotFoundError(
        f"未找到 NDILib.dll，请通过 --dll-dir 或环境变量 NIRSCAN_NDI_DLL_DIR 指定。\n已检查：\n  - {searched}"
    )


def load_ndi_assembly(dll_dir: Path) -> tuple[Any, Any, Any, bool]:
    required = ["NDILib.dll", "HPSocketCS.dll", "HPSocket4C_U.dll"]
    missing = [name for name in required if not (dll_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(f"DLL 目录缺少必要文件: {missing} (目录: {dll_dir})")

    dll_str = str(dll_dir.resolve())
    if hasattr(os, "add_dll_directory"):
        os.add_dll_directory(dll_str)
    os.environ["PATH"] = dll_str + os.pathsep + os.environ.get("PATH", "")
    if dll_str not in sys.path:
        sys.path.insert(0, dll_str)

    try:
        import clr  # type: ignore
    except ImportError as exc:
        raise RuntimeError("未安装 pythonnet，请先运行: python -m pip install pythonnet") from exc

    clr.AddReference(str(dll_dir / "NDILib.dll"))
    import System  # type: ignore
    import NirsDataInterface as ndi_ns  # type: ignore

    try:
        from Huichuang.NirScan.NDILib import TcpDataClient  # type: ignore
        has_conc = True
    except ImportError:
        from NDILib import TcpDataClient  # type: ignore
        has_conc = False
    return System, ndi_ns, TcpDataClient, has_conc


def get_local_lan_ipv4s() -> list[str]:
    """获取本机 RFC1918 局域网 IPv4 列表（优先当前活动出网网卡，跳过 198.18.x VPN TUN）。"""
    rfc1918 = (
        ipaddress.IPv4Network("192.168.0.0/16"),
        ipaddress.IPv4Network("10.0.0.0/8"),
        ipaddress.IPv4Network("172.16.0.0/12"),
    )
    ips: list[str] = []

    def _add(ip: str) -> None:
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if any(addr in net for net in rfc1918) and ip not in ips:
            ips.append(ip)

    # 1) 优先取默认路由对应的本机局域网出口 IP
    for probe_target in ("192.168.3.1", "192.168.1.1", "10.0.0.1", "8.8.8.8"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((probe_target, 80))
            _add(sock.getsockname()[0])
        except Exception:
            pass
        finally:
            sock.close()

    # 2) 若尚未获得出网私网 IP，再回退枚举本机其它 RFC1918 网卡（跳过常见虚拟网卡 .1）
    if not ips:
        try:
            for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                cand = res[4][0]
                if not cand.endswith(".1"):
                    _add(cand)
        except Exception:
            pass
    return ips


def _probe_tcp_open(ip: str, port: int, timeout: float) -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        if sock.connect_ex((ip, port)) == 0:
            return ip
    except Exception:
        pass
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return None


def discover_fnirs_ips_on_lan(
    port: int = DEFAULT_FNIRS_PORT,
    exclude_ips: set[str] | None = None,
    timeout: float = 0.35,
) -> list[str]:
    """在当前活动局域网 /24 网段内并行发现监听 TCP 5566 的主机。"""
    exclude = set(exclude_ips or ())
    local_ips = get_local_lan_ipv4s()
    exclude.update(local_ips)

    subnets: list[ipaddress.IPv4Network] = []
    for lip in local_ips:
        net = ipaddress.IPv4Network(f"{lip}/24", strict=False)
        if net not in subnets:
            subnets.append(net)

    found: list[str] = []
    for net in subnets:
        targets = [str(h) for h in net.hosts() if str(h) not in exclude]
        if not targets:
            continue
        with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
            futs = [pool.submit(_probe_tcp_open, ip, port, timeout) for ip in targets]
            for fut in concurrent.futures.as_completed(futs):
                hit = fut.result()
                if hit and hit not in found:
                    found.append(hit)
        if found:
            break
    return found


def build_candidate_ips(explicit_ip: str | None, cfg: dict[str, Any]) -> list[str]:
    """生成优先直连候选 IP 列表（若显式指定了 IP，则仅使用该 IP）。"""
    if explicit_ip:
        return [explicit_ip.strip()]

    env_ip = os.environ.get("NIRSCAN_IP", "").strip()
    cached = load_last_fnirs_endpoint()
    default_ip = str(cfg.get("fnirs", {}).get("default_ip") or DEFAULT_FNIRS_IP).strip()

    out: list[str] = []
    for ip in (env_ip, cached.get("ip") if cached else "", default_ip):
        if ip and ip not in out:
            out.append(ip)
    return out


def auto_connect_ndi(
    System: Any,
    ndi_ns: Any,
    TcpDataClient: Any,
    explicit_ip: str | None = None,
    port: int | None = None,
    connect_timeout: float | None = None,
    auto_discover: bool | None = None,
    wait_connect_sec: float = 0.0,
    attach_handlers: Callable[[Any], None] | None = None,
) -> tuple[Any, str, int]:
    """启动即自动直连 NirScan 端口（默认固定 5566），必要时自动扫描局域网发现并缓存新 IP。

    返回: (已连接的 TcpDataClient 实例, 实际连接 IP, 实际端口)
    """
    cfg = load_device_config()
    fnirs_cfg = cfg["fnirs"]
    target_port = int(port if port is not None else fnirs_cfg.get("port", DEFAULT_FNIRS_PORT))
    timeout_s = float(connect_timeout if connect_timeout is not None else fnirs_cfg.get("connect_timeout_s", 3.5))
    allow_discover = (
        bool(auto_discover)
        if auto_discover is not None
        else (bool(fnirs_cfg.get("auto_discover_subnet", True)) and explicit_ip is None)
    )
    discover_timeout = float(fnirs_cfg.get("discover_timeout_s", 0.35))

    def _try_one(ip: str) -> Any | None:
        client = TcpDataClient(ndi_ns.NirsDataInterface.OBJ_TYPE_DATA_CLIENT)
        conn_evt = threading.Event()
        fail_evt = threading.Event()

        def _on_conn(_s: Any, _e: Any) -> None:
            conn_evt.set()

        def _on_close(_s: Any, _e: Any) -> None:
            if not conn_evt.is_set():
                fail_evt.set()

        if attach_handlers is not None:
            attach_handlers(client)
        client.OnConnect += _on_conn
        client.OnClose += _on_close

        try:
            client.Connect(ip, System.UInt16(target_port))
        except Exception:
            try:
                client.Dispose()
            except Exception:
                pass
            return None

        deadline = time.perf_counter() + timeout_s
        while time.perf_counter() < deadline:
            if conn_evt.is_set():
                return client
            if fail_evt.is_set():
                break
            time.sleep(0.03)

        try:
            client.Stop()
            time.sleep(0.08)
            client.Dispose()
        except Exception:
            pass
        return None

    t_start = time.perf_counter()
    attempt = 0
    while True:
        attempt += 1
        candidates = build_candidate_ips(explicit_ip, cfg)
        tried: set[str] = set()

        for ip in candidates:
            tried.add(ip)
            print(f"[fNIRS 自动连接] 直连 {ip}:{target_port} ...", flush=True)
            client = _try_one(ip)
            if client is not None:
                save_last_fnirs_endpoint(ip, target_port)
                return client, ip, target_port

        if allow_discover:
            print(f"[fNIRS 自动发现] 预设 IP 未响应，正在扫描局域网 TCP {target_port} 端口...", flush=True)
            hits = discover_fnirs_ips_on_lan(port=target_port, exclude_ips=tried, timeout=discover_timeout)
            if hits:
                print(f"[fNIRS 自动发现] 发现开放 {target_port} 端口的主机: {hits}，等待槽位释放后直连...", flush=True)
                time.sleep(0.5)
                for ip in hits:
                    client = _try_one(ip)
                    if client is not None:
                        save_last_fnirs_endpoint(ip, target_port)
                        return client, ip, target_port

        elapsed = time.perf_counter() - t_start
        if wait_connect_sec <= 0 or elapsed >= wait_connect_sec:
            raise RuntimeError(
                f"未能自动连接到 NirScan TCP {target_port} 端口（已尝试 {sorted(tried)}）。\n"
                "请确认：\n"
                "  1) NirScan 主机与本机连在同一实验室 Wi-Fi；\n"
                f"  2) NirScan『设置 → 通讯 → TCP通讯』端口为 {target_port} 且按钮显示『停止』（服务在线）且『当前连接』为空。"
            )
        remain = max(0.0, wait_connect_sec - elapsed)
        print(f"[fNIRS 自动连接] 暂未发现端口 {target_port}（第 {attempt} 轮），2 秒后重试（剩余等待 {remain:.0f}s）...", flush=True)
        time.sleep(min(2.0, remain))
