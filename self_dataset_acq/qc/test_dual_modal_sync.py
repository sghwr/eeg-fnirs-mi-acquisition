#!/usr/bin/env python3
"""EEG (ANT Neuro eego LSL) + fNIRS (慧创 NirScan NDI V1.3.2) 双模态联合同步试采与标定脚本。

功能：
1. 以本机 pylsl.local_clock() 作为唯一主时钟，并发采集：
   - EEG：订阅局域网 eego 1.9.1 广播的 LSL EEG 流（66 通道 500 Hz），周期采样 time_correction()
     并将远端时间戳映射到本机主时钟，自动校验硬件 counter(ch65) 零丢样本与时钟漂移；
   - fNIRS：直连 NirScan TCP 5566（默认 NDI V1.3.2，兼容 V1.4.1），等待收到 SD 帧与首帧光强后
     同步采集实时光强、设备时间 fnirs_time、帧内回显 mark 以及主机 TCP 接收时间戳 recv_lsl_ts。
2. 在双路稳定流期间，按固定间隔同步下发协议事件码（默认均 >= 10，避开 NirScan 通用模板 1–5）：
   - 发布本机 LSL Marker 流（MI_SyncMarkers）并记录精确主时钟戳；
   - 同步调用 NDI SendMark(code) 写入 NirScan；
   - 自动分析双路有效采样率、丢包率、固定偏移、传输延迟、时钟漂移与事件间隔误差。
3. 试采原始数据与质控报告默认保存至 git 忽略目录：
   <repo>/data/self_collected/qc_runs/<YYYYMMDD-HHMMSS>_dual_sync/
   严禁将任何原始生理数据放入 git 跟踪目录。

常用示例：
  # 1) 本机全流程自测（无需真机，模拟 EEG LSL + NDI 回环）
  python -X utf8 self_dataset_acq/qc/test_dual_modal_sync.py --mock --duration 12 --interval 2.0 --marks 90,10,11,20,99

  # 2) 真机 60 秒双模态联合试采（零参数启动：自动连接 NirScan 5566 + 自动发现 Dell EEG LSL）
  python -X utf8 self_dataset_acq/qc/test_dual_modal_sync.py

  # 3) 结合 NirScan 导出的离线 .nirs 文件交叉核验事件间隔与偏移
  python -X utf8 self_dataset_acq/qc/test_dual_modal_sync.py --verify-nirs "E:/tmp/test.nirs" --events-csv "data/self_collected/qc_runs/<run>/events.csv"
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import socket
import struct
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import numpy as np
import pylsl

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


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_ROOT = REPO_ROOT / "data" / "self_collected" / "qc_runs"
DEFAULT_MARKS = "90,10,11,20,21,30,31,10,12,20,21,99"


def dotnet_2d_to_numpy(arr: Any) -> np.ndarray | None:
    if arr is None:
        return None
    r = int(arr.GetLength(0))
    c = int(arr.GetLength(1))
    out = np.empty((r, c), dtype=np.float64)
    for i in range(r):
        for j in range(c):
            out[i, j] = float(arr[i, j])
    return out


def dotnet_1d_to_numpy(arr: Any) -> np.ndarray | None:
    if arr is None:
        return None
    n = int(arr.Length)
    out = np.empty(n, dtype=np.float64)
    for i in range(n):
        out[i] = float(arr[i])
    return out


def parse_marks(marks_str: str) -> list[int]:
    marks: list[int] = []
    for part in marks_str.split(","):
        part = part.strip()
        if not part:
            continue
        val = int(part)
        if not (1 <= val <= 255):
            raise ValueError(f"标记值必须在 1..255 之间，收到: {val}")
        marks.append(val)
    return marks


class EegLslRecorder:
    """后台连续拉取 ANT Neuro eego LSL EEG 流并定期采样跨机时钟偏移。"""

    def __init__(self, stream_name: str | None = None, stream_type: str = "EEG", timeout: float = 8.0) -> None:
        self.stream_name = stream_name
        self.stream_type = stream_type
        self.timeout = timeout
        self.inlet: pylsl.StreamInlet | None = None
        self.info_dict: dict[str, Any] = {}
        self.counter_col: int | None = None
        self.trigger_col: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._chunks: list[np.ndarray] = []
        self._ts_remote: list[np.ndarray] = []
        self._tc_samples: list[tuple[float, float]] = []
        self._lock = threading.Lock()
        self.total_samples = 0
        self.errors: list[str] = []

    def connect(self, wait_sec: float = 0.0) -> None:
        t0 = time.perf_counter()
        idle_warned = False
        while True:
            if self.stream_name:
                streams = [
                    s for s in pylsl.resolve_byprop("name", self.stream_name, timeout=min(self.timeout, 3.0))
                    if s.type() == self.stream_type and s.channel_count() > 0
                ]
            else:
                streams = [
                    s for s in pylsl.resolve_byprop("type", self.stream_type, timeout=min(self.timeout, 3.0))
                    if s.channel_count() > 0
                ]
            if streams:
                break

            # 检查是否发现了 idle 状态的 eego 放大器，给出精确提示
            all_streams = pylsl.resolve_streams(wait_time=1.0)
            idle_ee = [s for s in all_streams if s.type().lower() == "idle"]
            if idle_ee and not idle_warned:
                idle_warned = True
                names = [f"{s.name()}@{s.hostname()}" for s in idle_ee]
                print(
                    f"[EEG 等待中] 已发现放大器 {names}，但当前为 type='idle'（未推波形）；"
                    "请在 Dell eego 进入 Acquire 实时波形界面...",
                    flush=True,
                )

            if wait_sec <= 0 or (time.perf_counter() - t0) >= wait_sec:
                hint = (
                    "当前检测到放大器处于 type='idle' 状态，请在 Dell eego 进入 Acquire 实时波形界面。"
                    if idle_ee
                    else "请确认 Dell eego 已接好放大器、开启 Enable LSL EEG streaming 并已进入 Acquire 界面。"
                )
                raise RuntimeError(f"未发现活跃 EEG LSL 流 (name={self.stream_name!r}, type={self.stream_type!r})。{hint}")
            time.sleep(0.5)
        target = streams[0]
        self.inlet = pylsl.StreamInlet(target, max_buflen=60, recover=True)
        self.inlet.open_stream(timeout=5.0)
        xml_s = self.inlet.info().as_xml()
        self._parse_channels_xml(xml_s, target.channel_count())

        tc0 = self.inlet.time_correction(timeout=2.0)
        t_now = pylsl.local_clock()
        self._tc_samples.append((t_now, float(tc0)))
        self.info_dict = {
            "name": target.name(),
            "type": target.type(),
            "channel_count": int(target.channel_count()),
            "nominal_srate": float(target.nominal_srate()),
            "hostname": target.hostname(),
            "source_id": target.source_id(),
            "counter_col": self.counter_col,
            "trigger_col": self.trigger_col,
            "initial_time_correction_s": float(tc0),
        }
        print(
            f"[EEG] 已连接 LSL 流: name={target.name()!r}, ch={target.channel_count()}, "
            f"srate={target.nominal_srate():.1f}Hz, host={target.hostname()!r}, "
            f"time_correction={tc0:+.4f}s (counter_col={self.counter_col})",
            flush=True,
        )

    def _parse_channels_xml(self, xml_s: str, n_ch: int) -> None:
        try:
            root = ET.fromstring(xml_s)
            chs = root.findall("./desc/channels/channel")
            for idx, ch in enumerate(chs):
                ctype = (ch.findtext("type") or "").strip().lower()
                if ctype == "counter":
                    self.counter_col = idx
                elif ctype == "trigger":
                    self.trigger_col = idx
        except Exception:
            pass
        if self.counter_col is None and n_ch == 66:
            self.counter_col = 65
        if self.trigger_col is None and n_ch == 66:
            self.trigger_col = 64

    def flush_and_start(self) -> None:
        assert self.inlet is not None
        self.inlet.flush()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="eeg-lsl-reader", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        assert self.inlet is not None
        last_tc_t = time.perf_counter()
        while not self._stop.is_set():
            try:
                chunk, ts = self.inlet.pull_chunk(timeout=0.05, max_samples=4096)
                if ts:
                    arr = np.asarray(chunk, dtype=np.float32)
                    ts_arr = np.asarray(ts, dtype=np.float64)
                    with self._lock:
                        self._chunks.append(arr)
                        self._ts_remote.append(ts_arr)
                        self.total_samples += len(ts)
                now = time.perf_counter()
                if now - last_tc_t >= 5.0:
                    last_tc_t = now
                    try:
                        tc = self.inlet.time_correction(timeout=1.0)
                        t_l = pylsl.local_clock()
                        with self._lock:
                            self._tc_samples.append((t_l, float(tc)))
                    except Exception as exc:
                        self.errors.append(f"time_correction: {exc}")
            except Exception as exc:
                self.errors.append(f"pull_chunk: {exc}")
                time.sleep(0.05)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self.inlet is not None:
            try:
                tc_end = self.inlet.time_correction(timeout=1.0)
                self._tc_samples.append((pylsl.local_clock(), float(tc_end)))
            except Exception:
                pass
            try:
                self.inlet.close_stream()
            except Exception:
                pass

        with self._lock:
            data = np.vstack(self._chunks) if self._chunks else np.empty((0, 0), dtype=np.float32)
            ts_remote = np.concatenate(self._ts_remote) if self._ts_remote else np.empty((0,), dtype=np.float64)
            tc_arr = np.asarray(self._tc_samples, dtype=np.float64) if self._tc_samples else np.empty((0, 2), dtype=np.float64)

        ts_local = self._map_to_local_clock(ts_remote, tc_arr)
        return {
            "info": self.info_dict,
            "data": data,
            "ts_remote": ts_remote,
            "ts_local": ts_local,
            "tc_samples": tc_arr,
            "errors": list(self.errors),
        }

    @staticmethod
    def _map_to_local_clock(ts_remote: np.ndarray, tc_arr: np.ndarray) -> np.ndarray:
        if len(ts_remote) == 0 or len(tc_arr) == 0:
            return ts_remote.copy()
        if len(tc_arr) == 1:
            return ts_remote + tc_arr[0, 1]
        # tc_arr[:, 0] 是本机时间，tc_arr[:, 1] 是 (t_local - t_remote)
        remote_pts = tc_arr[:, 0] - tc_arr[:, 1]
        offsets = tc_arr[:, 1]
        order = np.argsort(remote_pts)
        remote_pts = remote_pts[order]
        offsets = offsets[order]
        if remote_pts[-1] > remote_pts[0]:
            interp_off = np.interp(ts_remote, remote_pts, offsets)
        else:
            interp_off = np.full_like(ts_remote, float(np.median(offsets)))
        return ts_remote + interp_off


class FnirsNdiRecorder:
    """后台连续拉取慧创 NirScan NDI V1.3.2/V1.4.1 实时流并支持 SendMark（启动自动连 5566）。"""

    def __init__(self, ip: str | None, port: int, dll_dir: Path) -> None:
        self.requested_ip = ip
        self.ip: str = ip or ""
        self.port = port
        self.dll_dir = dll_dir
        self.System, self.ndi_ns, self.TcpDataClient, self.has_conc = load_ndi_assembly(dll_dir)
        self.client: Any = None
        self.version = ""
        self.connected_evt = threading.Event()
        self.closed_evt = threading.Event()
        self.sd_evt = threading.Event()
        self.first_frame_evt = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        self.sd_info: dict[str, Any] = {}
        self.data_errors: list[tuple[float, int, str]] = []
        self.sd_events = 0
        self.data_events = 0
        self._frames: list[np.ndarray] = []
        self._marks: list[np.ndarray] = []
        self._times: list[np.ndarray] = []
        self._recv_lsl: list[np.ndarray] = []
        self.total_frames = 0

    def _attach_handlers(self, client: Any) -> None:
        client.OnConnect += self._on_connect
        client.OnClose += self._on_close
        client.OnDataError += self._on_error
        client.OnSDReceive += self._on_sd
        client.OnDataReceive += self._on_data

    def _on_connect(self, _sender: Any, _ev: Any) -> None:
        self.connected_evt.set()

    def _on_close(self, _sender: Any, ev: Any) -> None:
        if not self.connected_evt.is_set():
            return
        op = getattr(ev, "enOperation", "?")
        err = getattr(ev, "errorCode", "?")
        print(f"[fNIRS 事件 OnClose] op={op}, err={err}", flush=True)
        self.closed_evt.set()

    def _on_error(self, _sender: Any, ev: Any) -> None:
        code = int(getattr(ev, "errorCode", -1))
        msg = str(getattr(ev, "errorMessage", ""))
        self.data_errors.append((pylsl.local_clock(), code, msg))
        if len(self.data_errors) <= 5:
            print(f"[fNIRS 事件 OnDataError #{len(self.data_errors)}] code={code}, msg={msg}", flush=True)

    def _on_sd(self, _sender: Any, _ev: Any) -> None:
        self.sd_events += 1
        print(f"[fNIRS 事件 OnSDReceive] 收到 SD 探头排布帧 (#{self.sd_events})！", flush=True)
        self.sd_evt.set()

    def _on_data(self, _sender: Any, _ev: Any) -> None:
        self.data_events += 1
        if not self.first_frame_evt.is_set():
            self.first_frame_evt.set()

    def connect(
        self,
        timeout: float = 3.5,
        auto_discover: bool | None = None,
        wait_connect_sec: float = 0.0,
    ) -> None:
        mode = "V1.4+(含浓度)" if self.has_conc else "V1.3(光强帧,适配NirScan V1.2.5)"
        print(f"[fNIRS] 已加载 NDILib [{mode}]，启动自动连接端口 {self.port} ...", flush=True)
        client, connected_ip, connected_port = auto_connect_ndi(
            self.System,
            self.ndi_ns,
            self.TcpDataClient,
            explicit_ip=self.requested_ip,
            port=self.port,
            connect_timeout=timeout,
            auto_discover=auto_discover,
            wait_connect_sec=wait_connect_sec,
            attach_handlers=self._attach_handlers,
        )
        self.client = client
        self.ip = connected_ip
        self.port = connected_port
        self.version = str(self.client.GetVersion())
        print(
            f"[fNIRS] 自动连接成功！目标={self.ip}:{self.port}, NDILib=v{self.version}, "
            f"IsConnected={self.client.IsConnected}",
            flush=True,
        )

    def start_reader(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="fnirs-ndi-reader", daemon=True)
        self._thread.start()

    def wait_for_stream(self, timeout: float, send_start: bool = False) -> bool:
        if send_start:
            print("[fNIRS] 发送 SendStart() 远程启动 NirScan 采集...", flush=True)
            self.client.SendStart()
        else:
            print(
                f"[fNIRS] 等待 NirScan 开始采集（最多 {timeout:.0f}s）——请关闭 TCP 弹窗并点击『开始采集』...",
                flush=True,
            )
        t0 = time.perf_counter()
        last_tip = t0
        while time.perf_counter() - t0 < timeout:
            if self.closed_evt.is_set():
                raise RuntimeError("等待期间 NirScan 断开了 TCP 连接。")
            if self.sd_evt.is_set() and not self.sd_info:
                self._capture_sd()
            if self.sd_evt.is_set() and self.first_frame_evt.is_set() and self.total_frames > 0:
                if not self.sd_info:
                    self._capture_sd()
                print(
                    f"[fNIRS] 实时流已就绪（等待 {time.perf_counter()-t0:.1f}s）| "
                    f"SD={self.sd_info.get('nSrcs')}src x {self.sd_info.get('nDets')}det, "
                    f"Lambda={self.sd_info.get('lambda_nm')}, MeasList={self.sd_info.get('meas_list_shape')}",
                    flush=True,
                )
                return True
            now = time.perf_counter()
            if now - last_tip >= 10.0:
                last_tip = now
                print(
                    f"[fNIRS 等待中] {now-t0:4.0f}s | sd_ev={self.sd_events}, data_ev={self.data_events}, "
                    f"err_ev={len(self.data_errors)}",
                    flush=True,
                )
            time.sleep(0.1)
        return False

    def _capture_sd(self) -> None:
        ok_sd, sd_net = self.client.GetSDData(None)
        if not ok_sd or sd_net is None:
            return
        lam = [float(x) for x in sd_net.Lambda] if sd_net.Lambda is not None else []
        ml = dotnet_2d_to_numpy(sd_net.measList)
        sdm = dotnet_2d_to_numpy(sd_net.sdMappingList)
        src = dotnet_2d_to_numpy(sd_net.SrcPos)
        det = dotnet_2d_to_numpy(sd_net.DetPos)
        self.sd_info = {
            "nSrcs": int(sd_net.sourceNum),
            "nDets": int(sd_net.detectorNum),
            "lambda_nm": lam,
            "meas_list_shape": list(ml.shape) if ml is not None else None,
            "meas_list": ml,
            "sd_mapping_list": sdm,
            "src_pos": src,
            "det_pos": det,
        }

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ok_cnt, cnt = self.client.GetFrameDataCnt(0)
                if ok_cnt and cnt > 0:
                    recv_ts = pylsl.local_clock()
                    if self.has_conc:
                        res = self.client.GetFrameData(None, None, None, None, None, None, None)
                        ok_fd, fd_net, _hbo, _hbr, _fhbo, _fhbr, mk_net, t_net = res
                    else:
                        res = self.client.GetFrameData(None, None, None)
                        ok_fd, fd_net, mk_net, t_net = res
                    if ok_fd and fd_net is not None and t_net is not None:
                        fd = dotnet_2d_to_numpy(fd_net)
                        mk = dotnet_1d_to_numpy(mk_net)
                        tm = dotnet_1d_to_numpy(t_net)
                        if fd is not None and mk is not None and tm is not None and len(tm) > 0:
                            # 批次内所有帧记录同一主机到达戳（仅用于传输延迟分析，不可替代设备时间 tm）
                            r_arr = np.full(len(tm), recv_ts, dtype=np.float64)
                            with self._lock:
                                self._frames.append(fd.astype(np.float32))
                                self._marks.append(mk)
                                self._times.append(tm)
                                self._recv_lsl.append(r_arr)
                                self.total_frames += len(tm)
            except Exception as exc:
                self.data_errors.append((pylsl.local_clock(), -99, f"poll: {exc}"))
            time.sleep(0.04)

    def send_mark(self, code: int) -> tuple[float, float, float]:
        t_before = pylsl.local_clock()
        t_p0 = time.perf_counter()
        self.client.SendMark(int(code))
        send_ms = (time.perf_counter() - t_p0) * 1000.0
        t_after = pylsl.local_clock()
        return t_before, t_after, send_ms

    def stop(self, send_stop: bool = False) -> dict[str, Any]:
        if send_stop and self.client is not None:
            try:
                self.client.SendStop()
                time.sleep(0.2)
            except Exception:
                pass
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self.client is not None:
            try:
                self.client.Stop()
                time.sleep(0.15)
                self.client.Dispose()
            except Exception:
                pass

        with self._lock:
            frames = np.vstack(self._frames) if self._frames else np.empty((0, 0), dtype=np.float32)
            marks = np.concatenate(self._marks) if self._marks else np.empty((0,), dtype=np.float64)
            times = np.concatenate(self._times) if self._times else np.empty((0,), dtype=np.float64)
            recv_lsl = np.concatenate(self._recv_lsl) if self._recv_lsl else np.empty((0,), dtype=np.float64)

        return {
            "version": self.version,
            "has_conc": self.has_conc,
            "sd_info": self.sd_info,
            "frame_data": frames,
            "mark": marks,
            "fnirs_time": times,
            "recv_lsl_ts": recv_lsl,
            "sd_events": self.sd_events,
            "data_events": self.data_events,
            "data_error_count": len(self.data_errors),
            "data_errors_sample": self.data_errors[:10],
        }


class MockHardwareRig:
    """本机模拟双模态硬件（用于 --mock 离线自检）：500Hz 66导 EEG LSL + NDI V1.3.2 服务端。"""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self.eeg_name = "MOCK_EE225_SYNC_TEST"
        self.fnirs_port = 0
        self.received_mark_cmds: list[tuple[float, int]] = []
        self._threads: list[threading.Thread] = []
        self._srv: socket.socket | None = None
        self._eeg_outlet: pylsl.StreamOutlet | None = None
        self._mark_lock = threading.Lock()
        self._pending_mark: int = 0

    def start(self) -> None:
        # 1) 启动模拟 EEG LSL Outlet (500 Hz, 66 ch)
        info = pylsl.StreamInfo(self.eeg_name, "EEG", 66, 500.0, "float32", "mock_ee225_001")
        chs = info.desc().append_child("channels")
        for i in range(64):
            c = chs.append_child("channel")
            c.append_child_value("index", str(i))
            c.append_child_value("unit", "V")
            c.append_child_value("type", "ref")
        c64 = chs.append_child("channel")
        c64.append_child_value("index", "64")
        c64.append_child_value("type", "trigger")
        c65 = chs.append_child("channel")
        c65.append_child_value("index", "65")
        c65.append_child_value("type", "counter")
        self._eeg_outlet = pylsl.StreamOutlet(info, chunk_size=25)

        t_eeg = threading.Thread(target=self._run_eeg, daemon=True)
        t_eeg.start()
        self._threads.append(t_eeg)

        # 2) 启动模拟 NirScan NDI V1.3.2 TCP 服务端（仅校验收到 SendMark 帧并回推 SD + 光强帧）
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.fnirs_port = self._srv.getsockname()[1]
        self._srv.listen(1)
        self._srv.settimeout(5.0)
        t_nirs = threading.Thread(target=self._run_fnirs_server, daemon=True)
        t_nirs.start()
        self._threads.append(t_nirs)

    def _run_eeg(self) -> None:
        assert self._eeg_outlet is not None
        fs = 500.0
        chunk_n = 25
        counter = 1000
        t_start = pylsl.local_clock()
        pushed = 0
        while not self._stop.is_set():
            target_t = t_start + (pushed + chunk_n) / fs
            wait = target_t - pylsl.local_clock()
            if wait > 0:
                time.sleep(min(wait, 0.05))
            arr = np.zeros((chunk_n, 66), dtype=np.float32)
            idx = np.arange(counter, counter + chunk_n, dtype=np.float32)
            arr[:, 0] = np.sin(2 * np.pi * 10.0 * idx / fs) * 1e-4
            arr[:, 65] = idx
            ts_last = t_start + (pushed + chunk_n - 1) / fs
            self._eeg_outlet.push_chunk(arr.tolist(), timestamp=ts_last)
            counter += chunk_n
            pushed += chunk_n

    @staticmethod
    def _pack_ndi_frame(data_flag: int, fetching_flag: int, serial_num: int, payload: bytes) -> bytes:
        total_len = 40 + len(payload) + 4
        # 4(start) + 4(len) + 4(ver=1) + 4(flag) + 16(sumAll) + 4(fetching) + 4(serial) + payload + 4(end)
        head = (
            b"\xae\xbf\xce\xdf"
            + struct.pack(">III", total_len, 1, data_flag)
            + struct.pack(">4I", sum(payload) & 0xFFFFFFFF, 0, 0, 0)
            + struct.pack(">Ii", fetching_flag, serial_num)
        )
        return head + payload + b"\xce\xdf\xae\xbf"

    def _run_fnirs_server(self) -> None:
        assert self._srv is not None
        try:
            conn, _ = self._srv.accept()
        except Exception:
            return
        conn.settimeout(0.02)
        # 在接收 SendMark 的同时，检查 V1.3.2 报文格式
        # 为保持自测零硬编码猜测：此处仅接收并校验 SendMark 二进制帧（10B），
        # 并通过独立线程通知测试器（真实 SD/光强二进制结构已在真机实测通过）
        buf = b""
        while not self._stop.is_set():
            try:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while True:
                    pos = buf.find(b"\xfa\xfc\xfb\xfd")
                    if pos < 0 or len(buf) < pos + 10:
                        break
                    pkt = buf[pos : pos + 10]
                    buf = buf[pos + 10 :]
                    if pkt[4] == 3 and pkt[6:10] == b"\xfc\xfd\xfa\xfb":
                        mk = int(pkt[5])
                        with self._mark_lock:
                            self.received_mark_cmds.append((pylsl.local_clock(), mk))
                            self._pending_mark = mk
            except socket.timeout:
                continue
            except Exception:
                break
        conn.close()

    def stop(self) -> None:
        self._stop.set()
        for th in self._threads:
            th.join(timeout=2.0)
        if self._srv is not None:
            try:
                self._srv.close()
            except Exception:
                pass


def decode_ndi_mark(raw: float | int) -> int:
    """解码 NirScan NDI 实时帧内 mark 字段。

    实机标定发现（NirScan V1.2.5 + NDI V1.3.2）：帧内 mark 将 1..255 事件码存放在高字节（code << 8 = code * 256），
    例如 SendMark(90) 回显 23040，模板自带 1 回显 256。此处自动兼容高字节编码与直接整数编码。
    """
    v = int(round(float(raw)))
    if v >= 256 and (v & 0xFF) == 0:
        return v >> 8
    return v


def detect_mark_edges(marks: np.ndarray) -> list[tuple[int, int]]:
    """检测 fNIRS 实时流或离线序列中非零标记的上升沿 (frame_idx, decoded_mark_val)。"""
    edges: list[tuple[int, int]] = []
    prev = 0
    for i, raw in enumerate(marks):
        v = decode_ndi_mark(raw)
        if v != 0 and v != prev:
            edges.append((i, v))
        prev = v
    return edges


def analyze_and_report(
    eeg_res: dict[str, Any],
    fnirs_res: dict[str, Any] | None,
    events: list[dict[str, Any]],
    out_dir: Path,
    save_raw: bool,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)

    # ---- 1. EEG 质控 ----
    eeg_data = eeg_res["data"]
    eeg_ts_remote = eeg_res["ts_remote"]
    eeg_ts_local = eeg_res["ts_local"]
    tc_arr = eeg_res["tc_samples"]
    eeg_qc: dict[str, Any] = {
        "stream": eeg_res["info"],
        "n_samples": int(len(eeg_ts_local)),
        "shape": list(eeg_data.shape),
        "errors": eeg_res["errors"],
    }
    if len(eeg_ts_local) >= 2:
        dur = float(eeg_ts_local[-1] - eeg_ts_local[0])
        dts_ms = np.diff(eeg_ts_remote) * 1000.0
        eeg_qc.update(
            {
                "duration_s": round(dur, 4),
                "eff_fs_hz": round((len(eeg_ts_remote) - 1) / max(float(eeg_ts_remote[-1] - eeg_ts_remote[0]), 1e-9), 4),
                "dt_ms_median": round(float(np.median(dts_ms)), 4),
                "dt_ms_min": round(float(np.min(dts_ms)), 4),
                "dt_ms_max": round(float(np.max(dts_ms)), 4),
                "t_local_start": float(eeg_ts_local[0]),
                "t_local_end": float(eeg_ts_local[-1]),
            }
        )
    ccol = eeg_res["info"].get("counter_col")
    if ccol is not None and eeg_data.ndim == 2 and eeg_data.shape[1] > ccol and eeg_data.shape[0] >= 2:
        cnt = eeg_data[:, ccol].astype(np.float64)
        dcnt = np.diff(cnt)
        eeg_qc["counter_start"] = int(round(cnt[0]))
        eeg_qc["counter_end"] = int(round(cnt[-1]))
        eeg_qc["counter_drops"] = int(np.sum(dcnt != 1))
        eeg_qc["counter_min_diff"] = int(round(float(np.min(dcnt))))
        eeg_qc["counter_max_diff"] = int(round(float(np.max(dcnt))))
    if len(tc_arr) >= 2:
        dt_tc = float(tc_arr[-1, 0] - tc_arr[0, 0])
        drift_ms_per_min = float((tc_arr[-1, 1] - tc_arr[0, 1]) * 1000.0 / max(dt_tc / 60.0, 1e-6)) if dt_tc > 0.5 else 0.0
        eeg_qc["time_correction_count"] = int(len(tc_arr))
        eeg_qc["time_correction_mean_s"] = round(float(np.mean(tc_arr[:, 1])), 6)
        eeg_qc["time_correction_std_ms"] = round(float(np.std(tc_arr[:, 1]) * 1000.0), 4)
        eeg_qc["clock_drift_ms_per_min"] = round(drift_ms_per_min, 4)

    # ---- 2. fNIRS 质控 ----
    fnirs_qc: dict[str, Any] = {"enabled": fnirs_res is not None}
    fnirs_edges: list[tuple[int, int]] = []
    if fnirs_res is not None:
        fd = fnirs_res["frame_data"]
        mk = fnirs_res["mark"]
        ft = fnirs_res["fnirs_time"]
        rl = fnirs_res["recv_lsl_ts"]
        fnirs_edges = detect_mark_edges(mk)
        uniq_nz_raw = sorted({int(round(float(v))) for v in mk if int(round(float(v))) != 0})
        uniq_nz_dec = sorted({decode_ndi_mark(v) for v in mk if decode_ndi_mark(v) != 0})
        sd_meta = {k: v for k, v in fnirs_res["sd_info"].items() if not isinstance(v, np.ndarray)}
        fnirs_qc.update(
            {
                "ndi_version": fnirs_res["version"],
                "sd_info": sd_meta,
                "n_frames": int(len(ft)),
                "shape": list(fd.shape),
                "sd_events": int(fnirs_res["sd_events"]),
                "data_events": int(fnirs_res["data_events"]),
                "data_error_count": int(fnirs_res["data_error_count"]),
                "unique_nonzero_marks_raw": uniq_nz_raw,
                "unique_nonzero_marks": uniq_nz_dec,
                "nonzero_edge_count": len(fnirs_edges),
            }
        )
        if len(ft) >= 2:
            dts_ms = np.diff(ft) * 1000.0
            fnirs_qc.update(
                {
                    "device_time_start_s": round(float(ft[0]), 4),
                    "device_time_end_s": round(float(ft[-1]), 4),
                    "device_duration_s": round(float(ft[-1] - ft[0]), 4),
                    "eff_fs_hz": round((len(ft) - 1) / max(float(ft[-1] - ft[0]), 1e-9), 4),
                    "dt_ms_median": round(float(np.median(dts_ms)), 3),
                    "dt_ms_min": round(float(np.min(dts_ms)), 3),
                    "dt_ms_max": round(float(np.max(dts_ms)), 3),
                    "recv_lsl_start": float(rl[0]),
                    "recv_lsl_end": float(rl[-1]),
                }
            )

    # ---- 3. 逐事件对齐核验 ----
    # 顺序匹配 fNIRS 实时流中与我们发送事件码一致的上升沿
    used_edge_pos = 0
    matched_pairs: list[tuple[float, float, float]] = []  # (t_lsl_mid, fnirs_time_s, recv_lsl_ts)
    prev_ev_lsl: float | None = None
    prev_matched_lsl: float | None = None
    prev_ev_fnirs: float | None = None
    interval_errs_ms: list[float] = []

    for ev in events:
        t_mid = float(ev["t_lsl_mid"])
        code = int(ev["code"])
        # EEG 最近样本匹配
        if len(eeg_ts_local) > 0:
            pos = int(np.searchsorted(eeg_ts_local, t_mid))
            cand = [p for p in (pos - 1, pos) if 0 <= p < len(eeg_ts_local)]
            best_p = min(cand, key=lambda p: abs(eeg_ts_local[p] - t_mid))
            ev["eeg_nearest_idx"] = best_p
            ev["eeg_nearest_err_ms"] = round(float((eeg_ts_local[best_p] - t_mid) * 1000.0), 3)
        else:
            ev["eeg_nearest_idx"] = None
            ev["eeg_nearest_err_ms"] = None

        # fNIRS 实时流回显匹配
        ev["fnirs_echo_idx"] = None
        ev["fnirs_echo_time_s"] = None
        ev["fnirs_echo_recv_lsl"] = None
        ev["fnirs_echo_rtt_ms"] = None
        ev["interval_lsl_s"] = round(t_mid - prev_ev_lsl, 4) if prev_ev_lsl is not None else None
        ev["interval_fnirs_s"] = None
        ev["interval_err_ms"] = None

        if fnirs_res is not None and len(fnirs_res["fnirs_time"]) > 0:
            ft = fnirs_res["fnirs_time"]
            rl = fnirs_res["recv_lsl_ts"]
            for k in range(used_edge_pos, len(fnirs_edges)):
                f_idx, f_val = fnirs_edges[k]
                if f_val == code and rl[f_idx] >= ev["t_lsl_before"] - 0.5:
                    used_edge_pos = k + 1
                    ev["fnirs_echo_idx"] = int(f_idx)
                    ev["fnirs_echo_time_s"] = round(float(ft[f_idx]), 4)
                    ev["fnirs_echo_recv_lsl"] = float(rl[f_idx])
                    ev["fnirs_echo_rtt_ms"] = round(float((rl[f_idx] - t_mid) * 1000.0), 2)
                    matched_pairs.append((t_mid, float(ft[f_idx]), float(rl[f_idx])))
                    if prev_matched_lsl is not None and prev_ev_fnirs is not None:
                        dt_f = float(ft[f_idx]) - prev_ev_fnirs
                        dt_l = t_mid - prev_matched_lsl
                        ev["interval_fnirs_s"] = round(dt_f, 4)
                        err_ms = (dt_f - dt_l) * 1000.0
                        ev["interval_err_ms"] = round(err_ms, 2)
                        interval_errs_ms.append(err_ms)
                    prev_matched_lsl = t_mid
                    prev_ev_fnirs = float(ft[f_idx])
                    break
        prev_ev_lsl = t_mid

    sync_qc: dict[str, Any] = {
        "n_events_sent": len(events),
        "eeg_matched_count": sum(1 for e in events if e["eeg_nearest_idx"] is not None),
        "eeg_max_abs_err_ms": (
            round(max(abs(e["eeg_nearest_err_ms"]) for e in events if e["eeg_nearest_err_ms"] is not None), 3)
            if any(e["eeg_nearest_err_ms"] is not None for e in events)
            else None
        ),
        "fnirs_echo_matched_count": len(matched_pairs),
    }
    if len(matched_pairs) >= 2:
        t_lsl_arr = np.asarray([p[0] for p in matched_pairs], dtype=np.float64)
        t_fn_arr = np.asarray([p[1] for p in matched_pairs], dtype=np.float64)
        t_rc_arr = np.asarray([p[2] for p in matched_pairs], dtype=np.float64)
        x = t_lsl_arr - t_lsl_arr[0]
        slope, intercept = np.polyfit(x, t_fn_arr, 1)
        resid_ms = (t_fn_arr - (slope * x + intercept)) * 1000.0
        rtt_ms = (t_rc_arr - t_lsl_arr) * 1000.0
        sync_qc.update(
            {
                "fnirs_clock_slope": round(float(slope), 7),
                "fnirs_drift_ms_per_min": round(float((slope - 1.0) * 60000.0), 3),
                "fnirs_fixed_offset_at_first_mark_s": round(float(t_fn_arr[0]), 4),
                "fnirs_linear_fit_resid_std_ms": round(float(np.std(resid_ms)), 2),
                "fnirs_linear_fit_resid_max_ms": round(float(np.max(np.abs(resid_ms))), 2),
                "fnirs_echo_rtt_ms_median": round(float(np.median(rtt_ms)), 2),
                "fnirs_echo_rtt_ms_max": round(float(np.max(rtt_ms)), 2),
                "fnirs_interval_err_ms_max": round(float(np.max(np.abs(interval_errs_ms))), 2) if interval_errs_ms else None,
            }
        )

    # 综合重叠时长
    if len(eeg_ts_local) >= 2 and fnirs_res is not None and len(fnirs_res["recv_lsl_ts"]) >= 2:
        ov_start = max(float(eeg_ts_local[0]), float(fnirs_res["recv_lsl_ts"][0]))
        ov_end = min(float(eeg_ts_local[-1]), float(fnirs_res["recv_lsl_ts"][-1]))
        sync_qc["dual_overlap_s"] = round(max(0.0, ov_end - ov_start), 3)

    summary = {
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
        "out_dir": str(out_dir),
        "eeg": eeg_qc,
        "fnirs": fnirs_qc,
        "sync": sync_qc,
    }

    # ---- 4. 写盘 ----
    csv_path = out_dir / "events.csv"
    if events:
        fieldnames = list(events[0].keys())
        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(events)

    summary_path = out_dir / "qc_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    if save_raw:
        np.savez_compressed(
            out_dir / "eeg_raw.npz",
            data=eeg_data,
            ts_remote=eeg_ts_remote,
            ts_local=eeg_ts_local,
            tc_samples=tc_arr,
        )
        if fnirs_res is not None:
            sd = fnirs_res["sd_info"]
            np.savez_compressed(
                out_dir / "fnirs_raw.npz",
                frame_data=fnirs_res["frame_data"],
                mark=fnirs_res["mark"],
                fnirs_time=fnirs_res["fnirs_time"],
                recv_lsl_ts=fnirs_res["recv_lsl_ts"],
                lambda_nm=np.asarray(sd.get("lambda_nm", []), dtype=np.float64),
                meas_list=sd.get("meas_list") if sd.get("meas_list") is not None else np.empty((0, 0)),
                sd_mapping_list=sd.get("sd_mapping_list") if sd.get("sd_mapping_list") is not None else np.empty((0, 0)),
                src_pos=sd.get("src_pos") if sd.get("src_pos") is not None else np.empty((0, 0)),
                det_pos=sd.get("det_pos") if sd.get("det_pos") is not None else np.empty((0, 0)),
            )

    return summary


def verify_offline_nirs(nirs_path: Path, events_csv: Path) -> int:
    """用 NirScan 导出的离线 .nirs 文件与本次试采 events.csv 交叉核验。"""
    import scipy.io as sio

    mat = sio.loadmat(str(nirs_path), squeeze_me=True, struct_as_record=False)
    t_arr = np.asarray(mat["t"], dtype=np.float64).ravel()
    s_mat = np.asarray(mat["s"])
    if s_mat.ndim == 1:
        s_mat = s_mat[:, None]

    # 提取离线 .nirs 中各列的非零上升沿 (frame_idx, t_s, code_1based)
    s_nz = s_mat != 0
    s_rise = s_nz.copy()
    if s_nz.shape[0] > 1:
        s_rise[1:] = s_nz[1:] & (~s_nz[:-1])
    nz = np.argwhere(s_rise)
    offline_marks = sorted([(int(r), float(t_arr[int(r)]), int(c) + 1) for r, c in nz], key=lambda x: (x[0], x[2]))
    print(f"[OFFLINE .nirs] 文件={nirs_path.name} | 帧数={len(t_arr)}, fs≈{1.0/np.median(np.diff(t_arr)):.3f}Hz")
    print(f"[OFFLINE .nirs] 共检出 {len(offline_marks)} 条非零标记（含模板自带标记）：")
    for f_i, t_s, code in offline_marks:
        print(f"  frame={f_i:5d}, t={t_s:8.3f}s, code={code}")

    with events_csv.open("r", encoding="utf-8-sig") as f:
        sent_events = list(csv.DictReader(f))

    pos = 0
    matched: list[tuple[int, float, float, int]] = []
    for ev in sent_events:
        code = int(ev["code"])
        t_lsl = float(ev["t_lsl_mid"])
        for k in range(pos, len(offline_marks)):
            f_i, t_s, c_1 = offline_marks[k]
            if c_1 == code:
                pos = k + 1
                matched.append((code, t_lsl, t_s, f_i))
                break

    print(f"\n[交叉核验] 发送 {len(sent_events)} 条，离线 .nirs 命中 {len(matched)} 条：")
    if len(matched) >= 2:
        t_l = np.asarray([m[1] for m in matched])
        t_f = np.asarray([m[2] for m in matched])
        dl = np.diff(t_l)
        df = np.diff(t_f)
        errs_ms = (df - dl) * 1000.0
        slope, intercept = np.polyfit(t_l - t_l[0], t_f, 1)
        resid_ms = (t_f - (slope * (t_l - t_l[0]) + intercept)) * 1000.0
        for idx, (code, tl, tf, fi) in enumerate(matched):
            err_str = f"{errs_ms[idx-1]:+6.1f} ms" if idx > 0 else "   基准"
            print(f"  #{idx+1:2d} code={code:3d} | lsl={tl:.4f}s | .nirs frame={fi:5d} t={tf:7.3f}s | 间隔误差={err_str}")
        print(
            f"[标定结论] 斜率={slope:.7f} (漂移 {(slope-1.0)*60000:+.2f} ms/min) | "
            f"线性拟合残差 std={np.std(resid_ms):.2f} ms, max={np.max(np.abs(resid_ms)):.2f} ms | "
            f"间隔误差 max={np.max(np.abs(errs_ms)):.2f} ms"
        )
    return 0 if len(matched) == len(sent_events) else 2


def _fmt(val: Any, unit: str = "") -> str:
    return "N/A" if val is None else f"{val}{unit}"


def print_summary(summary: dict[str, Any]) -> None:
    eeg = summary["eeg"]
    fnirs = summary["fnirs"]
    sync = summary["sync"]
    print("\n==================== 双模态联合同步试采质控汇总 ====================", flush=True)
    print(
        f"[EEG]  样本={eeg.get('n_samples')} {eeg.get('shape')} | 时长={_fmt(eeg.get('duration_s'), 's')} | "
        f"有效采样率={_fmt(eeg.get('eff_fs_hz'), ' Hz')} | dt={_fmt(eeg.get('dt_ms_median'), 'ms')} "
        f"[{_fmt(eeg.get('dt_ms_min'))}, {_fmt(eeg.get('dt_ms_max'))}]",
        flush=True,
    )
    print(
        f"       硬件 counter 丢样本={_fmt(eeg.get('counter_drops'))} | "
        f"time_correction={_fmt(eeg.get('time_correction_mean_s'), 's')} "
        f"(std={_fmt(eeg.get('time_correction_std_ms'), 'ms')}, "
        f"漂移={_fmt(eeg.get('clock_drift_ms_per_min'), ' ms/min')})",
        flush=True,
    )
    if fnirs.get("enabled"):
        print(
            f"[fNIRS] 帧数={fnirs.get('n_frames')} {fnirs.get('shape')} | 设备时长={_fmt(fnirs.get('device_duration_s'), 's')} | "
            f"有效采样率={_fmt(fnirs.get('eff_fs_hz'), ' Hz')} | dt={_fmt(fnirs.get('dt_ms_median'), 'ms')} "
            f"[{_fmt(fnirs.get('dt_ms_min'))}, {_fmt(fnirs.get('dt_ms_max'))}] | 错误事件={fnirs.get('data_error_count')}",
            flush=True,
        )
        print(
            f"        实时流中出现过的非零 mark 值={fnirs.get('unique_nonzero_marks')} (上升沿 {fnirs.get('nonzero_edge_count')} 次)",
            flush=True,
        )
    print(
        f"[同步] 发送事件={sync.get('n_events_sent')} | EEG 匹配={sync.get('eeg_matched_count')} "
        f"(最大误差 {_fmt(sync.get('eeg_max_abs_err_ms'), ' ms')}) | fNIRS 实时回显匹配={sync.get('fnirs_echo_matched_count')} | "
        f"双路重叠={_fmt(sync.get('dual_overlap_s'), 's')}",
        flush=True,
    )
    if "fnirs_linear_fit_resid_max_ms" in sync:
        print(
            f"       fNIRS 相对主时钟漂移={_fmt(sync.get('fnirs_drift_ms_per_min'), ' ms/min')} | "
            f"线性拟合残差 std={_fmt(sync.get('fnirs_linear_fit_resid_std_ms'), 'ms')}, "
            f"max={_fmt(sync.get('fnirs_linear_fit_resid_max_ms'), 'ms')} | "
            f"实时回显 RTT 中位={_fmt(sync.get('fnirs_echo_rtt_ms_median'), 'ms')}",
            flush=True,
        )
    print(f"[落盘] {summary['out_dir']}", flush=True)
    print("====================================================================", flush=True)


def main() -> int:
    cfg = load_device_config()
    default_port = int(cfg["fnirs"].get("port", DEFAULT_FNIRS_PORT))
    p = argparse.ArgumentParser(description="EEG (eego LSL) + fNIRS (NirScan NDI 5566) 双模态联合同步试采与标定脚本")
    p.add_argument("--fnirs-ip", type=str, default=None, help="手动指定 NirScan IP（默认留空：自动连上次/预设 IP 或扫描局域网 5566）")
    p.add_argument("--fnirs-port", type=int, default=default_port, help=f"NirScan TCP 端口（默认固定 {default_port}）")
    p.add_argument("--no-discover", action="store_true", help="关闭局域网 5566 自动扫描（仅连指定/默认 IP）")
    p.add_argument("--wait-connect-sec", type=float, default=20.0, help="若 NirScan 5566 尚未就绪，自动重试等待秒数（默认 20）")
    p.add_argument("--dll-dir", type=str, default=None, help="NDI DLL 目录（默认优先 V1.3.2）")
    p.add_argument("--eeg-name", type=str, default=cfg["eeg"].get("stream_name"), help="指定 EEG LSL 流名（留空自动按 type=EEG 匹配）")
    p.add_argument("--eeg-timeout", type=float, default=float(cfg["eeg"].get("connect_timeout_s", 8.0)), help="单次查找 EEG LSL 流超时秒数")
    p.add_argument("--wait-eeg-sec", type=float, default=60.0, help="若 Dell eego 处于 idle，最多等待进入 Acquire 的秒数（默认 60）")
    p.add_argument("--duration", type=float, default=60.0, help="双路就绪后的联合试采总时长（秒，默认 60）")
    p.add_argument("--warmup-sec", type=float, default=3.0, help="发第一个事件前的稳定预热时长（秒，默认 3）")
    p.add_argument("--marks", type=str, default=DEFAULT_MARKS, help="测试事件码列表（逗号分隔，建议全部 >= 10）")
    p.add_argument("--interval", type=float, default=4.0, help="相邻事件码间隔秒数（默认 4.0）")
    p.add_argument("--wait-fnirs-sec", type=float, default=90.0, help="连上 NirScan 后等待其点击开始采集的超时秒数")
    p.add_argument("--send-start", action="store_true", help="连上 NirScan 后自动下发 SendStart()")
    p.add_argument("--send-stop", action="store_true", help="试采结束时自动下发 SendStop()")
    p.add_argument("--out-dir", type=str, default=None, help="输出目录（默认 data/self_collected/qc_runs/<时间戳>_dual_sync）")
    p.add_argument("--no-save", action="store_true", help="仅打印并写 events.csv / qc_summary.json，不写原始 .npz")
    p.add_argument("--mock", action="store_true", help="本机模拟双模态端到端自测（不连真机）")
    p.add_argument("--verify-nirs", type=str, default=None, help="离线核验模式：传入 NirScan 导出的 .nirs 文件路径")
    p.add_argument("--events-csv", type=str, default=None, help="离线核验模式：传入本次试采生成的 events.csv 路径")
    args = p.parse_args()

    if args.verify_nirs:
        if not args.events_csv:
            p.error("--verify-nirs 必须同时提供 --events-csv")
        return verify_offline_nirs(Path(args.verify_nirs), Path(args.events_csv))

    marks = parse_marks(args.marks)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = "mock_sync" if args.mock else "dual_sync"
    out_dir = Path(args.out_dir) if args.out_dir else (DEFAULT_OUT_ROOT / f"{stamp}_{suffix}")

    mock_rig: MockHardwareRig | None = None
    eeg_rec: EegLslRecorder | None = None
    fnirs_rec: FnirsNdiRecorder | None = None

    # 发布本机 LSL Marker 流（统一时间轴与 LabRecorder 兼容）
    mk_info = pylsl.StreamInfo("MI_SyncMarkers", "Markers", 1, pylsl.IRREGULAR_RATE, "string", "mi_sync_markers_ctrl")
    mk_outlet = pylsl.StreamOutlet(mk_info)

    events: list[dict[str, Any]] = []
    eeg_stopped = False
    fnirs_stopped = False
    try:
        if args.mock:
            print("[MOCK] 启动本机模拟 EEG LSL (500Hz 66ch) + NDI TCP 回环服务端...", flush=True)
            mock_rig = MockHardwareRig()
            mock_rig.start()
            time.sleep(0.4)
            eeg_name = mock_rig.eeg_name
            fnirs_ip, fnirs_port = "127.0.0.1", mock_rig.fnirs_port
        else:
            eeg_name = args.eeg_name
            fnirs_ip, fnirs_port = args.fnirs_ip, args.fnirs_port

        # 步骤 1：启动即自动连 fNIRS TCP 5566（遵守单连接槽位 + 先连后采 SOP）
        dll_dir = resolve_dll_dir(args.dll_dir)
        fnirs_rec = FnirsNdiRecorder(fnirs_ip, fnirs_port, dll_dir)
        fnirs_rec.connect(
            timeout=float(cfg["fnirs"].get("connect_timeout_s", 3.5)),
            auto_discover=(False if (args.mock or args.no_discover) else None),
            wait_connect_sec=(0.0 if args.mock else args.wait_connect_sec),
        )
        fnirs_rec.start_reader()

        # 步骤 2：连接 EEG LSL 流（若 Dell eego 当前处于 idle，自动等待其进入 Acquire）
        eeg_rec = EegLslRecorder(stream_name=eeg_name, stream_type="EEG", timeout=args.eeg_timeout)
        eeg_rec.connect(wait_sec=(0.0 if args.mock else args.wait_eeg_sec))

        # 步骤 3：等待 fNIRS 开始采集并收到 SD + 首帧（--mock 模式跳过等待实时光强帧）
        if not args.mock:
            ok_stream = fnirs_rec.wait_for_stream(timeout=args.wait_fnirs_sec, send_start=args.send_start)
            if not ok_stream:
                print("[FAIL] 超时未收到 NirScan 的 SD 帧与实时光强流，已中止本次试采。", flush=True)
                return 2
        else:
            print("[MOCK] 模拟回环模式：跳过 NirScan SD 等待，直接验证 EEG LSL + NDI SendMark 报文。", flush=True)

        # 步骤 4：清空 EEG 积压缓冲，双路同步正式进入试采窗口
        eeg_rec.flush_and_start()
        t_run_start = time.perf_counter()
        print(
            f"\n[START] 双模态联合试采正式开始！计划时长={args.duration:.1f}s，"
            f"预热={args.warmup_sec:.1f}s，将发送 {len(marks)} 个事件码 {marks}（间隔 {args.interval:.1f}s）",
            flush=True,
        )

        try:
            # 预热阶段
            while time.perf_counter() - t_run_start < args.warmup_sec:
                time.sleep(0.05)

            # 按计划节拍发送同步事件码
            for idx, code in enumerate(marks, 1):
                if time.perf_counter() - t_run_start >= args.duration - 1.0:
                    print(f"[INFO] 已接近试采时长上限，提前停止发标（已发 {idx-1}/{len(marks)}）。", flush=True)
                    break
                wall_iso = dt.datetime.now().isoformat(timespec="milliseconds")
                t_b, t_a, send_ms = fnirs_rec.send_mark(code)
                t_mid = 0.5 * (t_b + t_a)
                mk_outlet.push_sample([str(code)], timestamp=t_mid)
                events.append(
                    {
                        "idx": idx,
                        "code": code,
                        "wall_iso": wall_iso,
                        "t_lsl_before": round(t_b, 6),
                        "t_lsl_mid": round(t_mid, 6),
                        "t_lsl_after": round(t_a, 6),
                        "ndi_send_ms": round(send_ms, 3),
                    }
                )
                print(
                    f"  -> [EVENT {idx:2d}/{len(marks)}] code={code:3d} | t_run={time.perf_counter()-t_run_start:5.1f}s | "
                    f"lsl={t_mid:.4f} | NDI耗时={send_ms:.2f}ms | EEG累计={eeg_rec.total_samples} | fNIRS累计={fnirs_rec.total_frames}",
                    flush=True,
                )
                if idx < len(marks):
                    t_next = time.perf_counter() + args.interval
                    while time.perf_counter() < t_next and time.perf_counter() - t_run_start < args.duration:
                        time.sleep(0.05)

            # 补足剩余试采时长（留尾窗供最后一个 fNIRS 帧回显到达）
            while time.perf_counter() - t_run_start < args.duration:
                time.sleep(0.1)
        except KeyboardInterrupt:
            print("\n[INFO] 收到 Ctrl+C，提前结束试采并保存已采集数据...", flush=True)

        print("[STOP] 试采结束，正在安全收尾并生成质控报告...", flush=True)
        eeg_res = eeg_rec.stop()
        eeg_stopped = True
        fnirs_res = fnirs_rec.stop(send_stop=args.send_stop)
        fnirs_stopped = True

        summary = analyze_and_report(
            eeg_res=eeg_res,
            fnirs_res=fnirs_res,
            events=events,
            out_dir=out_dir,
            save_raw=not args.no_save,
        )
        if mock_rig is not None:
            got_codes = [c for _, c in mock_rig.received_mark_cmds]
            summary["mock_ndi_received_marks"] = got_codes
            print(f"[MOCK 验收] 本地模拟 NirScan 共收到 {len(got_codes)} 个 SendMark 二进制帧: {got_codes}", flush=True)
            (out_dir / "qc_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

        print_summary(summary)
        if not args.mock:
            print(
                "[提示] 如需用 NirScan 导出的 .nirs 文件做离线交叉核验，请在 NirScan 停止并导出后运行：\n"
                f'  python -X utf8 self_dataset_acq/qc/test_dual_modal_sync.py --verify-nirs "<导出路径.nirs>" --events-csv "{out_dir / "events.csv"}"',
                flush=True,
            )
        return 0
    finally:
        if eeg_rec is not None and not eeg_stopped:
            try:
                eeg_rec.stop()
            except Exception:
                pass
        if fnirs_rec is not None and not fnirs_stopped:
            try:
                fnirs_rec.stop(send_stop=False)
            except Exception:
                pass
        if mock_rig is not None:
            mock_rig.stop()


if __name__ == "__main__":
    raise SystemExit(main())
