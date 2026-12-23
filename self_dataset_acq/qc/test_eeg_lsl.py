#!/usr/bin/env python3
"""ANT Neuro eego（LSL）发现、实时波形接收与无线 Marker 发送质控脚本。

用途：
1. --loopback：本机自检 pylsl Outlet <-> Inlet（含 EEG 模拟流 + Marker 流）；
2. --scan：扫描同一局域网内所有活跃的 LSL 数据流（如 eego 广播的 EEG 流）；
3. --listen-eeg：订阅局域网中的 EEG LSL 流，实时打印通道名、采样率、样本数与电压统计；
4. --send-markers：在本机发布 LSL Markers 流（默认 name='MI_Markers', type='Markers'），
   供 eego 1.9.1（或 LabRecorder）订阅并定时发送测试事件码（10, 11, 12, 13, 14, 99）。
"""

from __future__ import annotations

import argparse
import threading
import time
from typing import Any

import numpy as np
import pylsl


def describe_stream(info: pylsl.StreamInfo) -> str:
    return (
        f"name={info.name()!r}, type={info.type()!r}, "
        f"ch={info.channel_count()}, srate={info.nominal_srate():.2f}Hz, "
        f"fmt={info.channel_format()}, host={info.hostname()!r}, "
        f"source_id={info.source_id()!r}"
    )


def extract_channel_labels(inlet: pylsl.StreamInlet) -> list[str]:
    info = inlet.info()
    labels: list[str] = []
    try:
        ch = info.desc().child("channels").child("channel")
        while not ch.empty():
            lbl = ch.child_value("label") or ch.child_value("name") or ""
            labels.append(lbl)
            ch = ch.next_sibling("channel")
    except Exception:
        pass
    return labels


def run_scan(wait_sec: float) -> list[pylsl.StreamInfo]:
    print(f"[SCAN] 正在扫描局域网 LSL 流（等待 {wait_sec:.1f}s，liblsl={pylsl.library_version()}）...", flush=True)
    streams = pylsl.resolve_streams(wait_time=wait_sec)
    print(f"[SCAN] 共发现 {len(streams)} 个 LSL 流：", flush=True)
    for idx, s in enumerate(streams, 1):
        print(f"  [{idx}] {describe_stream(s)}", flush=True)
    return streams


def run_listen_eeg(
    stream_name: str | None,
    stream_type: str,
    wait_sec: float,
    duration: float,
) -> int:
    print(
        f"[EEG] 查找 LSL 流 (name={stream_name!r}, type={stream_type!r}, timeout={wait_sec:.1f}s)...",
        flush=True,
    )
    if stream_name:
        streams = pylsl.resolve_byprop("name", stream_name, timeout=wait_sec)
    elif stream_type:
        streams = pylsl.resolve_byprop("type", stream_type, timeout=wait_sec)
    else:
        streams = pylsl.resolve_streams(wait_time=wait_sec)

    if not streams:
        print("[FAIL] 未发现匹配的 EEG LSL 流。请确认：", flush=True)
        print("  1) Dell 笔记本与本机连在同一实验室 Wi-Fi；", flush=True)
        print("  2) eego 软件已开启 LSL 输出（且正在采集/预览）；", flush=True)
        print("  3) 双方 Windows 防火墙允许 eego / python 通过局域网 UDP/TCP。", flush=True)
        return 2

    target = streams[0]
    print(f"[EEG] 已锁定流: {describe_stream(target)}", flush=True)
    inlet = pylsl.StreamInlet(target, max_buflen=30, recover=True)
    inlet.open_stream(timeout=5.0)
    labels = extract_channel_labels(inlet)
    time_corr = inlet.time_correction(timeout=2.0)
    print(
        f"[EEG] 已打开 Inlet | 时钟偏移估计 time_correction={time_corr:+.4f}s | "
        f"通道标签({len(labels)}个)={labels[:12]}{'...' if len(labels) > 12 else ''}",
        flush=True,
    )

    total_samples = 0
    t0 = time.perf_counter()
    last_print = t0
    buf_samples = 0
    last_chunk_arr: np.ndarray | None = None
    last_ts_range: tuple[float, float] | None = None
    all_counters: list[np.ndarray] = []
    all_timestamps: list[np.ndarray] = []

    while time.perf_counter() - t0 < duration:
        chunk, timestamps = inlet.pull_chunk(timeout=0.5, max_samples=2048)
        if timestamps:
            arr = np.asarray(chunk, dtype=np.float64)
            ts_arr = np.asarray(timestamps, dtype=np.float64)
            n = len(timestamps)
            total_samples += n
            buf_samples += n
            last_chunk_arr = arr
            last_ts_range = (timestamps[0], timestamps[-1])
            all_timestamps.append(ts_arr)
            if arr.shape[1] >= 66:
                all_counters.append(arr[:, 65])

        now = time.perf_counter()
        if now - last_print >= 1.0:
            elapsed = now - t0
            est_fs = buf_samples / max(now - last_print, 1e-6)
            if last_chunk_arr is not None and last_ts_range is not None:
                ch_std = np.std(last_chunk_arr, axis=0)
                preview = [round(float(x), 3) for x in last_chunk_arr[-1, : min(5, last_chunk_arr.shape[1])]]
                print(
                    f"[实时EEG] t={elapsed:5.1f}s | 新增={buf_samples:4d} (~{est_fs:6.1f}Hz) | "
                    f"累计={total_samples:6d} | ts={last_ts_range[0]:.3f}..{last_ts_range[1]:.3f} | "
                    f"前5导末值={preview} | ch0_std={float(ch_std[0]):.3f}",
                    flush=True,
                )
            else:
                print(f"[等待EEG] t={elapsed:5.1f}s | 累计样本={total_samples}", flush=True)
            buf_samples = 0
            last_print = now

    inlet.close_stream()
    if all_timestamps:
        ts_all = np.concatenate(all_timestamps)
        if len(ts_all) >= 2:
            eff_fs = (len(ts_all) - 1) / max(float(ts_all[-1] - ts_all[0]), 1e-9)
            dts_ms = np.diff(ts_all) * 1000.0
            print(
                f"[质控] 有效采样率={eff_fs:.3f}Hz | dt_ms median={np.median(dts_ms):.4f} "
                f"[{dts_ms.min():.4f}, {dts_ms.max():.4f}]",
                flush=True,
            )
    if all_counters:
        cnt_all = np.concatenate(all_counters)
        if len(cnt_all) >= 2:
            dcnt = np.diff(cnt_all)
            drops = int(np.sum(dcnt != 1))
            print(
                f"[质控] 硬件 counter(ch65): {cnt_all[0]:.0f}..{cnt_all[-1]:.0f} | "
                f"diff=[{dcnt.min():.0f}, {dcnt.max():.0f}] | 丢样本数={drops}",
                flush=True,
            )
    print(f"[DONE] EEG 监听结束，总计收到 {total_samples} 个样本。", flush=True)
    return 0 if total_samples > 0 else 3


def run_send_markers(
    name: str,
    marks: list[str],
    wait_before_sec: float,
    interval: float,
    hold_after_sec: float,
) -> int:
    info = pylsl.StreamInfo(
        name=name,
        type="Markers",
        channel_count=1,
        nominal_srate=pylsl.IRREGULAR_RATE,
        channel_format="string",
        source_id=f"{name}_ctrl_pc",
    )
    outlet = pylsl.StreamOutlet(info)
    print(
        f"[MARKER] 已发布 LSL Marker 流: {describe_stream(info)}",
        flush=True,
    )
    if wait_before_sec > 0:
        print(f"[MARKER] 等待 {wait_before_sec:.1f}s 供 eego/接收端发现并订阅本流...", flush=True)
        t_w = time.perf_counter()
        while time.perf_counter() - t_w < wait_before_sec:
            if outlet.have_consumers():
                print(
                    f"[MARKER] 检测到已有订阅者连接（等待了 {time.perf_counter() - t_w:.1f}s）！",
                    flush=True,
                )
                break
            time.sleep(0.25)
        else:
            print("[MARKER] 暂未检测到订阅者，仍按计划发送测试标记。", flush=True)

    for idx, mk in enumerate(marks, 1):
        lsl_ts = pylsl.local_clock()
        outlet.push_sample([mk], timestamp=lsl_ts)
        print(
            f"  -> ({idx}/{len(marks)}) 已推 Marker={mk!r} | lsl_clock={lsl_ts:.4f} | "
            f"have_consumers={outlet.have_consumers()}",
            flush=True,
        )
        if idx < len(marks):
            time.sleep(interval)

    if hold_after_sec > 0:
        print(f"[MARKER] 保持流存活 {hold_after_sec:.1f}s...", flush=True)
        time.sleep(hold_after_sec)
    print("[DONE] Marker 发送流程结束。", flush=True)
    return 0


def run_loopback() -> int:
    print(f"[LOOPBACK] pylsl={pylsl.__version__}, liblsl={pylsl.library_version()}", flush=True)
    info = pylsl.StreamInfo(
        name="SelfTest_Markers",
        type="Markers",
        channel_count=1,
        nominal_srate=pylsl.IRREGULAR_RATE,
        channel_format="string",
        source_id="selftest_markers_001",
    )
    outlet = pylsl.StreamOutlet(info)
    received: list[tuple[list[str], float]] = []
    ready_evt = threading.Event()

    def _recv() -> None:
        streams = pylsl.resolve_byprop("source_id", "selftest_markers_001", timeout=5.0)
        if not streams:
            return
        inlet = pylsl.StreamInlet(streams[0])
        inlet.open_stream(timeout=3.0)
        ready_evt.set()
        for _ in range(3):
            sample, ts = inlet.pull_sample(timeout=3.0)
            if sample is not None:
                received.append((sample, ts))
        inlet.close_stream()

    th = threading.Thread(target=_recv, daemon=True)
    th.start()
    if not ready_evt.wait(timeout=6.0):
        print("[FAIL] 回环接收端未能发现本机 LSL 流。", flush=True)
        return 2

    for mk in ["10", "11", "99"]:
        outlet.push_sample([mk])
        time.sleep(0.1)
    th.join(timeout=5.0)
    print(f"[LOOPBACK] 收到 {len(received)} 条标记: {[(s[0], round(t, 4)) for s, t in received]}", flush=True)
    return 0 if [s[0] for s, _ in received] == ["10", "11", "99"] else 3


def main() -> int:
    p = argparse.ArgumentParser(description="ANT Neuro eego LSL 发现、实时波形接收与打标质控脚本")
    p.add_argument("--loopback", action="store_true", help="本机回环验证 pylsl 收发")
    p.add_argument("--scan", action="store_true", help="扫描局域网所有 LSL 流")
    p.add_argument("--listen-eeg", action="store_true", help="实时监听并打印局域网 EEG LSL 流")
    p.add_argument("--send-markers", action="store_true", help="发布 LSL Markers 流并发送测试标记")
    p.add_argument("--stream-name", type=str, default=None, help="指定监听的 EEG 流名称")
    p.add_argument("--stream-type", type=str, default="EEG", help="指定监听的 LSL 流类型（默认 EEG）")
    p.add_argument("--marker-name", type=str, default="MI_Markers", help="发布的 Marker 流名称")
    p.add_argument("--marks", type=str, default="10,11,12,13,14,99", help="逗号分隔的测试标记")
    p.add_argument("--wait-sec", type=float, default=5.0, help="扫描/等待发现超时秒数")
    p.add_argument("--wait-consumer-sec", type=float, default=20.0, help="发标前等待接收端订阅的秒数")
    p.add_argument("--interval", type=float, default=1.0, help="相邻标记间隔秒数")
    p.add_argument("--duration", type=float, default=15.0, help="监听 EEG 的持续秒数")
    p.add_argument("--hold-after-sec", type=float, default=3.0, help="发完标后保持流在线的秒数")
    args = p.parse_args()

    if args.loopback:
        return run_loopback()
    if args.scan:
        run_scan(args.wait_sec)
        return 0
    if args.listen_eeg:
        return run_listen_eeg(args.stream_name, args.stream_type, args.wait_sec, args.duration)
    if args.send_markers:
        marks = [x.strip() for x in args.marks.split(",") if x.strip()]
        return run_send_markers(
            args.marker_name,
            marks,
            args.wait_consumer_sec,
            args.interval,
            args.hold_after_sec,
        )

    run_scan(args.wait_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
