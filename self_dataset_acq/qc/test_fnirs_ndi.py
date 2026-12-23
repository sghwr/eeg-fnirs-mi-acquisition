#!/usr/bin/env python3
"""慧创 NirScan / NirSmart NDI（默认自动直连 TCP 5566）连通性与无线打标质控脚本。

用途：
1. 本机验证 pythonnet 加载官方 NDILib.dll（默认优先 V1.3.2，兼容 V1.4.1）是否正常（--dry-run / --loopback）；
2. 启动即自动连接实验室 fNIRS 电脑的 NirScan TCP 5566 端口（优先上次成功 IP / device_config.json 默认 IP，
   不可达时自动扫描局域网 5566 端口并记住新 IP，无需每次手填 --ip）；
3. 通过官方 TcpDataClient.SendMark(mark) 发送 1-255 标记，验证 NirScan 是否收到指令；
4. 若 NirScan 开始采集，检查能否实时接收 SD 探头排布、光强帧、mark 与 time。

说明：
- 闭源 DLL 不纳入 git，默认依次查找：
  1) --dll-dir 参数
  2) 环境变量 NIRSCAN_NDI_DLL_DIR
  3) <repo>/data/self_collected/vendor/ndi_v1.3.2/DLL
  4) 同门本地暂存目录（如存在）
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

ACQ_ROOT = Path(__file__).resolve().parents[1]
if str(ACQ_ROOT / "software") not in sys.path:
    sys.path.insert(0, str(ACQ_ROOT / "software"))

from fnirs_ndi import (  # noqa: E402
    DEFAULT_FNIRS_PORT,
    auto_connect_ndi,
    load_device_config,
    load_ndi_assembly,
    resolve_dll_dir,
)


def dot_net_2d_shape(arr: Any) -> tuple[int, ...] | None:
    if arr is None:
        return None
    rank = getattr(arr, "Rank", None)
    if rank is not None:
        return tuple(int(arr.GetLength(i)) for i in range(int(rank)))
    try:
        return (len(arr),)
    except TypeError:
        return None


def dot_net_1d_list(arr: Any) -> list[float]:
    if arr is None:
        return []
    return [float(arr[i]) for i in range(int(arr.Length))]


def tcp_preflight(ip: str, port: int, timeout: float = 3.0) -> tuple[bool, float, str]:
    t0 = time.perf_counter()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((ip, port))
        rtt_ms = (time.perf_counter() - t0) * 1000.0
        return True, rtt_ms, "TCP 端口可达"
    except Exception as exc:
        rtt_ms = (time.perf_counter() - t0) * 1000.0
        return False, rtt_ms, f"{type(exc).__name__}: {exc}"
    finally:
        sock.close()


def parse_marks(marks_str: str) -> list[int]:
    if not marks_str.strip():
        return []
    marks: list[int] = []
    for part in marks_str.split(","):
        part = part.strip()
        if not part:
            continue
        val = int(part)
        if not (1 <= val <= 255):
            raise ValueError(f"标记值必须在 1–255 之间，收到: {val}")
        marks.append(val)
    return marks


def run_loopback_server() -> tuple[int, list[bytes], threading.Thread, threading.Event]:
    received: list[bytes] = []
    stop_evt = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    srv.settimeout(5.0)

    def _serve() -> None:
        try:
            conn, _ = srv.accept()
        except Exception:
            srv.close()
            return
        conn.settimeout(0.3)
        try:
            while not stop_evt.is_set():
                try:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    received.append(chunk)
                except socket.timeout:
                    continue
        finally:
            conn.close()
            srv.close()

    th = threading.Thread(target=_serve, daemon=True)
    th.start()
    return port, received, th, stop_evt


def main() -> int:
    cfg = load_device_config()
    default_port = int(cfg["fnirs"].get("port", DEFAULT_FNIRS_PORT))
    parser = argparse.ArgumentParser(description="慧创 NirScan NDI（启动默认自动连 TCP 5566）连通性与无线打标测试")
    parser.add_argument("--ip", type=str, default=None, help="手动指定 NirScan IP（留空则自动连上次/预设 IP 或扫描局域网 5566）")
    parser.add_argument("--port", type=int, default=default_port, help=f"NirScan TCP 端口号（默认固定 {default_port}）")
    parser.add_argument("--no-discover", action="store_true", help="关闭局域网 5566 自动扫描")
    parser.add_argument("--wait-connect-sec", type=float, default=15.0, help="NirScan 5566 未就绪时的自动重试等待秒数（默认 15）")
    parser.add_argument("--dll-dir", type=str, default=None, help="包含 NDILib.dll 的目录路径")
    parser.add_argument("--marks", type=str, default="11,12,13,14", help="要发送的测试标记（1-255，逗号分隔；留空则不发）")
    parser.add_argument("--interval", type=float, default=1.0, help="相邻测试标记的间隔秒数（默认 1.0）")
    parser.add_argument("--wait-stream-sec", type=float, default=0.0, help="发标前最多等待 NirScan 开始推送 SD/数据帧的秒数（默认 0）")
    parser.add_argument("--listen-sec", type=float, default=3.0, help="发标后监听 SD/数据帧的秒数（默认 3.0）")
    parser.add_argument("--connect-timeout", type=float, default=float(cfg["fnirs"].get("connect_timeout_s", 3.5)), help="单次等待 NDI OnConnect 的超时秒数")
    parser.add_argument("--preflight", action="store_true", help="连接前额外执行原始 TCP 端口预检（仅显式指定 --ip 时生效，默认关闭）")
    parser.add_argument("--skip-preflight", action="store_true", help="（兼容旧参数，现默认不执行预检）")
    parser.add_argument("--dry-run", action="store_true", help="仅测试本机加载 NDILib.dll 与初始化，不发起网络连接")
    parser.add_argument("--loopback", action="store_true", help="本机回环测试：启临时本地端口验证连接与 SendMark 报文发送")
    args = parser.parse_args()

    dll_dir = resolve_dll_dir(args.dll_dir)
    print(f"[1/5] 使用 NDI DLL 目录: {dll_dir}")

    System, ndi_ns, TcpDataClient, has_conc = load_ndi_assembly(dll_dir)
    if args.dry_run:
        probe_client = TcpDataClient(ndi_ns.NirsDataInterface.OBJ_TYPE_DATA_CLIENT)
        print(
            f"[2/5] NDILib 加载成功: Version={probe_client.GetVersion()} | "
            f"模式={'V1.4+(含浓度)' if has_conc else 'V1.3(光强帧,适配NirScan V1.2.5)'} | "
            f"默认缓存={probe_client.GetBufferSize(0)[1]} 帧"
        )
        probe_client.Dispose()
        print("[OK] --dry-run 本机加载自检通过。")
        return 0

    print(
        f"[2/5] NDILib 加载成功 | 模式={'V1.4+(含浓度)' if has_conc else 'V1.3(光强帧,适配NirScan V1.2.5)'}"
    )

    marks = parse_marks(args.marks)

    loopback_state = None
    target_ip = args.ip
    target_port = args.port
    if args.loopback:
        lb_port, lb_received, lb_thread, lb_stop = run_loopback_server()
        loopback_state = (lb_received, lb_thread, lb_stop)
        target_ip = "127.0.0.1"
        target_port = lb_port
        print(f"[3/5] 已启动本机回环监听: {target_ip}:{target_port}")
    else:
        if target_ip and args.preflight and not args.skip_preflight:
            ok, rtt_ms, msg = tcp_preflight(target_ip, target_port, timeout=min(3.0, args.connect_timeout))
            if not ok:
                print(f"[FAIL] 原始 TCP 端口预检失败 ({target_ip}:{target_port}, {rtt_ms:.1f} ms): {msg}")
                return 2
            print(f"[3/5] 原始 TCP 预检通过: {target_ip}:{target_port} (RTT={rtt_ms:.1f} ms)")
            time.sleep(0.25)
        else:
            ip_hint = target_ip if target_ip else "自动发现(上次IP/默认IP/局域网5566)"
            print(f"[3/5] 目标服务: {ip_hint} : {target_port}（跳过原始预检，启动自动直连 NDI）")

    connected_evt = threading.Event()
    closed_evt = threading.Event()
    sd_evt = threading.Event()
    frame_events = 0

    def on_connect(_sender: Any, ev: Any) -> None:
        conn_id = getattr(ev, "connId", "?")
        print(f"  [事件 OnConnect] 已连接 NirScan NDI 服务 (connId={conn_id})")
        connected_evt.set()

    def on_close(_sender: Any, ev: Any) -> None:
        if not connected_evt.is_set():
            return
        op = getattr(ev, "enOperation", "?")
        err = getattr(ev, "errorCode", "?")
        print(f"  [事件 OnClose] 连接断开 (enOperation={op}, errorCode={err})")
        closed_evt.set()

    def on_error(_sender: Any, ev: Any) -> None:
        code = getattr(ev, "errorCode", "?")
        msg = getattr(ev, "errorMessage", "")
        print(f"  [事件 OnDataError] code={code}, msg={msg}")

    def on_sd(_sender: Any, _ev: Any) -> None:
        print("  [事件 OnSDReceive] 收到探头排布 SD 帧！")
        sd_evt.set()

    def on_data(_sender: Any, _ev: Any) -> None:
        nonlocal frame_events
        frame_events += 1

    def attach_handlers(cli: Any) -> None:
        cli.OnConnect += on_connect
        cli.OnClose += on_close
        cli.OnDataError += on_error
        cli.OnSDReceive += on_sd
        cli.OnDataReceive += on_data

    client: Any = None
    try:
        print(f"[4/5] 启动自动连接 NDI 端口 {target_port} ...")
        client, connected_ip, connected_port = auto_connect_ndi(
            System,
            ndi_ns,
            TcpDataClient,
            explicit_ip=target_ip,
            port=target_port,
            connect_timeout=args.connect_timeout,
            auto_discover=(False if (args.loopback or args.no_discover) else None),
            wait_connect_sec=(0.0 if args.loopback else args.wait_connect_sec),
            attach_handlers=attach_handlers,
        )
        srv_state_fn = getattr(client, "GetServerState", None)
        srv_state = srv_state_fn() if callable(srv_state_fn) else "N/A"
        print(
            f"  NDI 连接就绪: 目标={connected_ip}:{connected_port}, Version={client.GetVersion()}, "
            f"IsConnected={client.IsConnected}, ServerState={srv_state}"
        )

        if args.wait_stream_sec > 0 and not args.loopback:
            print(f"  等待 NirScan 开始采集并推送数据（最多 {args.wait_stream_sec:.1f}s）...")
            t_wait0 = time.perf_counter()
            while time.perf_counter() - t_wait0 < args.wait_stream_sec:
                if sd_evt.is_set() or frame_events > 0:
                    print(f"  已检测到采集流（用时 {time.perf_counter() - t_wait0:.2f}s，sd={sd_evt.is_set()}，frames={frame_events}），再等 1.0s 稳定后发标...")
                    time.sleep(1.0)
                    break
                time.sleep(0.1)
            else:
                print("  等待超时，未检测到 SD/数据帧，仍继续尝试发送标记。")

        if marks:
            print(f"[5/5] 依次发送 {len(marks)} 个测试标记: {marks}（间隔 {args.interval}s）...")
            for idx, mk in enumerate(marks, 1):
                t_send = time.perf_counter()
                client.SendMark(int(mk))
                elapsed_ms = (time.perf_counter() - t_send) * 1000.0
                print(f"  -> ({idx}/{len(marks)}) 已发送 SendMark({mk}) | 本地调用耗时 {elapsed_ms:.2f} ms")
                if idx < len(marks):
                    time.sleep(args.interval)
        else:
            print("[5/5] --marks 为空，跳过发标，直接监听数据。")

        if args.listen_sec > 0 and not args.loopback:
            print(f"  监听 SD 与实时帧数据 {args.listen_sec:.1f}s（若 NirScan 已点『开始采集』将看到实时数据）...")
            time.sleep(args.listen_sec)
            ok_sd, sd_net = client.GetSDData(None)
            if ok_sd and sd_net is not None:
                print(
                    "  [SD 数据] "
                    f"nSrcs={sd_net.sourceNum}, nDets={sd_net.detectorNum}, "
                    f"Lambda={list(sd_net.Lambda) if sd_net.Lambda is not None else None}, "
                    f"measList_shape={dot_net_2d_shape(sd_net.measList)}"
                )
            else:
                print("  [SD 数据] 暂未收到 SD（正常现象：只有 NirScan 点击『开始采集』后才会推送 SD 与波形帧）。")

            ok_cnt, cnt = client.GetFrameDataCnt(0)
            print(f"  [数据帧] 回调次数={frame_events}, 缓冲区帧数={cnt} (ok={ok_cnt})")
            if ok_cnt and cnt > 0:
                if has_conc:
                    res = client.GetFrameData(None, None, None, None, None, None, None)
                    ok_fd, frame_data, hbo, hbr, fhbo, fhbr, mk_arr, t_arr = res
                else:
                    res = client.GetFrameData(None, None, None)
                    ok_fd, frame_data, mk_arr, t_arr = res
                    hbo = hbr = None
                t_list = dot_net_1d_list(t_arr)
                mk_raw = [int(round(x)) for x in dot_net_1d_list(mk_arr)]
                mk_dec = [(v >> 8) if (v >= 256 and (v & 0xFF) == 0) else v for v in mk_raw]
                nonzero_marks = [(i, m, t_list[i] if i < len(t_list) else None) for i, m in enumerate(mk_dec) if m != 0]
                conc_msg = f", HbO={dot_net_2d_shape(hbo)}, HbR={dot_net_2d_shape(hbr)}" if has_conc else ""
                print(
                    f"  [已取出帧] ok={ok_fd}, frameData={dot_net_2d_shape(frame_data)}{conc_msg}, "
                    f"time范围={t_list[0]:.3f}..{t_list[-1]:.3f}s" if t_list else f"  [已取出帧] ok={ok_fd}"
                )
                print(f"  [帧内回显的非零 mark] {nonzero_marks[:20]}")
        elif args.loopback:
            time.sleep(0.3)

    finally:
        if client is not None:
            client.Stop()
            time.sleep(0.15)
            client.Dispose()
        if loopback_state is not None:
            lb_received, lb_thread, lb_stop = loopback_state
            lb_stop.set()
            lb_thread.join(timeout=2.0)
            print(f"  [回环验收] 本地模拟服务端共收到 {len(lb_received)} 个 TCP 数据包：")
            for i, pkt in enumerate(lb_received):
                print(f"    pkt[{i}] len={len(pkt)} hex={pkt.hex(' ')}")

    print("[DONE] 测试流程正常结束。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
