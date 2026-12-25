#!/usr/bin/env python3
"""EEG (ANT Neuro eego LSL 全通道含 BIP) + fNIRS (慧创 NirScan NDI V1.3.2 自动连 5566) 后台同步采集引擎。

核心特性：
1. 启动即自动连接 NirScan TCP 5566 与选定 EEG 主机（ANT Neuro eego LSL），全程不断链；
2. EEG LSL 自动解析 XML 全通道元数据（兼容 64 ref + trig + cnt = 66 ch，或含 24 BIP = 90 ch 等任意配置）；
3. 支持按阶段/Run 原子切片即时落盘（segments/<stage>_eeg.npz / _fnirs.npz / _qc.json），防止中途意外丢失已完成数据；
4. 实时维护 events.csv、trials.csv（完整覆盖方案要求全部字段，严格区分 fNIRS 设备时间与主机 TCP 到达时间）与 run_ratings.csv；
5. 内置 live / mock / demo 三种模式：mock 模式提供本机 90 通道（含 24 BIP）EEG LSL + 11 Hz NDI 回环服务端，支持端到端无硬件自测。
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import socket
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import numpy as np
import pylsl

from fnirs_ndi import (
    DEFAULT_FNIRS_PORT,
    auto_connect_ndi,
    decode_ndi_mark,
    load_ndi_assembly,
    resolve_dll_dir,
)


EVENTS_CSV_FIELDS = [
    "seq",
    "stage",
    "run_id",
    "trial_id",
    "mi_class",
    "event_name",
    "code",
    "wall_iso",
    "t_exp_s",
    "t_lsl_before",
    "t_lsl_mid",
    "t_lsl_after",
    "ndi_send_ms",
    "fnirs_latest_dev_time_s",
    "fnirs_latest_recv_lsl",
]

TRIALS_CSV_FIELDS = [
    "Subject_ID",
    "Session_ID",
    "Run_ID",
    "Trial_ID",
    "MI_Class",
    "PsychoPy_Time",
    "Cue_Onset",
    "MI_Onset",
    "MI_Offset",
    "Rest_Onset",
    "Rest_Active_Onset",
    "Rest_Offset",
    "ITI_Duration",
    "Quiet_Buffer_Duration",
    "LSL_Marker_Timestamp",
    "fNIRS_Device_Timestamp",
    "TCP_Receive_Timestamp",
    "Fatigue_Score",
    "MI_Clarity_Score",
    "Self_Acc_Score",
]

RUN_RATINGS_FIELDS = [
    "Subject_ID",
    "Session_ID",
    "Run_ID",
    "Completed_At",
    "Fatigue_Score",
    "MI_Clarity_Score",
    "Acc_UL",
    "Acc_DL",
    "Acc_UR",
    "Acc_DR",
    "Acc_Mean",
    "EEG_Samples",
    "EEG_Counter_Drops",
    "fNIRS_Frames",
    "fNIRS_Errors",
    "fNIRS_Sat_Channels",
    "Notes",
]


def _dotnet_2d_to_numpy(arr: Any) -> np.ndarray | None:
    if arr is None:
        return None
    r = int(arr.GetLength(0))
    c = int(arr.GetLength(1))
    out = np.empty((r, c), dtype=np.float64)
    for i in range(r):
        for j in range(c):
            out[i, j] = float(arr[i, j])
    return out


def _dotnet_1d_to_numpy(arr: Any) -> np.ndarray | None:
    if arr is None:
        return None
    n = int(arr.Length)
    out = np.empty(n, dtype=np.float64)
    for i in range(n):
        out[i] = float(arr[i])
    return out


def _host_matches(
    stream_host: str,
    target_host: str | None,
    stream_name: str = "",
    source_id: str = "",
) -> bool:
    """按目标主机名匹配 LSL 流（大小写不敏感，兼容 .local 后缀与 eego_<host> 命名）。"""
    if not target_host:
        return True
    th = target_host.strip().lower()
    if not th:
        return True
    sh = (stream_host or "").strip().lower()
    if sh:
        return sh == th or sh.startswith(th + ".") or (th in sh)
    return th in (stream_name or "").lower() or th in (source_id or "").lower()


class LiveEegRecorder:
    """自适应全通道（含 BIP）EEG LSL 后台采集器，支持按主机名选择与按阶段切片落盘。"""

    def __init__(self, eeg_cfg: dict[str, Any]) -> None:
        self.cfg = eeg_cfg
        self.stream_name: str | None = eeg_cfg.get("stream_name")
        self.target_hostname: str | None = (str(eeg_cfg.get("hostname")).strip() or None) if eeg_cfg.get("hostname") else None
        self.station_label: str = str(eeg_cfg.get("station_label") or self.target_hostname or "EEG 主机")
        self.stream_type: str = str(eeg_cfg.get("stream_type") or "EEG")
        self.connect_timeout_s: float = float(eeg_cfg.get("connect_timeout_s", 8.0))
        self.high_amp_warn_uv: float = float(eeg_cfg.get("high_amp_warn_uv", 250.0))

        self.inlet: pylsl.StreamInlet | None = None
        self.connected = False
        self.status_msg = "未连接"
        self.stream_info: dict[str, Any] = {}
        self.channels_meta: list[dict[str, Any]] = []
        self.ref_cols: list[int] = []
        self.bip_cols: list[int] = []
        self.trigger_col: int | None = None
        self.counter_col: int | None = None

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._chunks: list[np.ndarray] = []
        self._ts_remote: list[np.ndarray] = []
        self._tc_samples: list[tuple[float, float]] = []
        self._last_counter_val: int | None = None
        self._seg_counter_drops = 0
        self.total_samples = 0
        self.total_counter_drops = 0
        self.last_chunk_lsl = 0.0
        self.recent_high_amp_ch = 0
        self.errors: list[str] = []

    def connect(self, wait_sec: float = 0.0, stop_flag: threading.Event | None = None) -> bool:
        t0 = time.perf_counter()
        self.status_msg = f"正在搜索 {self.station_label} LSL 流..."
        while True:
            if stop_flag is not None and stop_flag.is_set():
                return False
            if self.stream_name:
                all_eeg = [
                    s for s in pylsl.resolve_byprop("name", self.stream_name, timeout=min(self.connect_timeout_s, 2.5))
                    if s.type() == self.stream_type and s.channel_count() > 0
                ]
            else:
                all_eeg = [
                    s for s in pylsl.resolve_byprop("type", self.stream_type, timeout=min(self.connect_timeout_s, 2.5))
                    if s.channel_count() > 0
                ]
            streams = [
                s for s in all_eeg
                if _host_matches(s.hostname(), self.target_hostname, s.name(), s.source_id())
            ]
            if streams:
                break
            all_s = pylsl.resolve_streams(wait_time=0.8)
            idle_ee = [
                s for s in all_s
                if s.type().lower() == "idle"
                and _host_matches(s.hostname(), self.target_hostname, s.name(), s.source_id())
            ]
            other_eeg = [
                s for s in all_eeg
                if not _host_matches(s.hostname(), self.target_hostname, s.name(), s.source_id())
            ]
            if idle_ee:
                self.status_msg = f"检测到 {self.station_label} ({idle_ee[0].name()}) 处于 idle，请在 eego 进入 Acquire"
            elif other_eeg and self.target_hostname:
                other_hosts = ", ".join(sorted({(s.hostname() or s.name()) for s in other_eeg}))
                self.status_msg = f"发现其他主机 EEG 流({other_hosts})，正等待目标主机 {self.target_hostname}..."
            else:
                self.status_msg = f"未发现 {self.station_label} 的 EEG LSL 流（请确认 eego 已进入 Acquire）"
            if wait_sec <= 0 or (time.perf_counter() - t0) >= wait_sec:
                return False
            time.sleep(0.3)

        target = streams[0]
        self.inlet = pylsl.StreamInlet(target, max_buflen=120, recover=True)
        self.inlet.open_stream(timeout=5.0)
        xml_s = self.inlet.info().as_xml()
        self._parse_channels_xml(xml_s, int(target.channel_count()))

        tc0 = float(self.inlet.time_correction(timeout=2.0))
        with self._lock:
            self._tc_samples.append((pylsl.local_clock(), tc0))

        self.stream_info = {
            "name": target.name(),
            "type": target.type(),
            "channel_count": int(target.channel_count()),
            "nominal_srate": float(target.nominal_srate()),
            "hostname": target.hostname(),
            "target_hostname": self.target_hostname,
            "station_label": self.station_label,
            "source_id": target.source_id(),
            "ref_count": len(self.ref_cols),
            "bip_count": len(self.bip_cols),
            "trigger_col": self.trigger_col,
            "counter_col": self.counter_col,
            "initial_time_correction_s": tc0,
        }
        self.inlet.flush()
        self.connected = True
        host_tag = f"@{target.hostname()}" if target.hostname() else ""
        self.status_msg = (
            f"已连接 {target.name()}{host_tag} ({target.channel_count()}ch: "
            f"{len(self.ref_cols)}ref+{len(self.bip_cols)}bip, {target.nominal_srate():.0f}Hz)"
        )
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="live-eeg-lsl", daemon=True)
        self._thread.start()
        return True

    def _parse_channels_xml(self, xml_s: str, n_ch: int) -> None:
        meta: list[dict[str, Any]] = []
        ref_cols: list[int] = []
        bip_cols: list[int] = []
        trigger_col: int | None = None
        counter_col: int | None = None
        try:
            root = ET.fromstring(xml_s)
            chs = root.findall("./desc/channels/channel")
            for idx, ch in enumerate(chs):
                ctype = (ch.findtext("type") or "").strip().lower()
                label = (ch.findtext("label") or ch.findtext("index") or f"ch{idx}").strip()
                unit = (ch.findtext("unit") or "").strip()
                meta.append({"col": idx, "label": label, "type": ctype or "unknown", "unit": unit})
                if ctype == "counter":
                    counter_col = idx
                elif ctype in ("trigger", "trg"):
                    trigger_col = idx
                elif ctype in ("bip", "bipolar", "eog", "emg", "aux"):
                    bip_cols.append(idx)
                elif ctype in ("ref", "referential", "eeg"):
                    ref_cols.append(idx)
        except Exception:
            pass

        if len(meta) != n_ch:
            meta = [{"col": i, "label": f"ch{i}", "type": "unknown", "unit": ""} for i in range(n_ch)]
            if n_ch >= 2:
                trigger_col = n_ch - 2 if trigger_col is None else trigger_col
                counter_col = n_ch - 1 if counter_col is None else counter_col
            if not ref_cols:
                ref_cols = list(range(min(64, max(0, n_ch - 2))))
                if n_ch > 66:
                    bip_cols = list(range(64, n_ch - 2))

        self.channels_meta = meta
        self.ref_cols = ref_cols
        self.bip_cols = bip_cols
        self.trigger_col = trigger_col
        self.counter_col = counter_col

    def _loop(self) -> None:
        assert self.inlet is not None
        last_tc_t = time.perf_counter()
        while not self._stop.is_set():
            try:
                chunk, ts = self.inlet.pull_chunk(timeout=0.05, max_samples=4096)
                if ts:
                    arr = np.asarray(chunk, dtype=np.float32)
                    ts_arr = np.asarray(ts, dtype=np.float64)
                    drops = 0
                    if self.counter_col is not None and arr.shape[1] > self.counter_col:
                        cnt = np.rint(arr[:, self.counter_col]).astype(np.int64)
                        if self._last_counter_val is not None:
                            if cnt[0] != self._last_counter_val + 1:
                                drops += 1
                        if len(cnt) >= 2:
                            drops += int(np.sum(np.diff(cnt) != 1))
                        self._last_counter_val = int(cnt[-1])

                    high_amp = 0
                    if self.ref_cols and arr.shape[0] >= 4:
                        ref_slice = arr[:, self.ref_cols]
                        # eego 1.9.1 实发单位为 V（满量程 ~0.084），eego 1.11 XML 标 Volt 但实发为 uV（满量程 ~83886）
                        scale = 1.0 if float(np.max(np.abs(ref_slice))) > 1.0 else 1e6
                        stds_uv = np.std(ref_slice, axis=0) * scale
                        high_amp = int(np.sum(stds_uv > self.high_amp_warn_uv))

                    with self._lock:
                        self._chunks.append(arr)
                        self._ts_remote.append(ts_arr)
                        self.total_samples += len(ts)
                        self.total_counter_drops += drops
                        self._seg_counter_drops += drops
                        self.last_chunk_lsl = pylsl.local_clock()
                        self.recent_high_amp_ch = high_amp

                now = time.perf_counter()
                if now - last_tc_t >= 5.0:
                    last_tc_t = now
                    try:
                        tc = float(self.inlet.time_correction(timeout=1.0))
                        with self._lock:
                            self._tc_samples.append((pylsl.local_clock(), tc))
                    except Exception as exc:
                        self.errors.append(f"time_correction: {exc}")
            except Exception as exc:
                self.errors.append(f"pull_chunk: {exc}")
                time.sleep(0.05)

    def clear_segment_buffer(self) -> None:
        """兼容保留（已弃用：为保证全程零样本丢弃，请使用 flush_segment() 切出保存）。"""
        self.flush_segment()

    @staticmethod
    def _map_to_local(ts_remote: np.ndarray, tc_arr: np.ndarray) -> np.ndarray:
        if len(ts_remote) == 0 or len(tc_arr) == 0:
            return ts_remote.copy()
        if len(tc_arr) == 1:
            return ts_remote + tc_arr[0, 1]
        remote_pts = tc_arr[:, 0] - tc_arr[:, 1]
        offsets = tc_arr[:, 1]
        order = np.argsort(remote_pts)
        remote_pts = remote_pts[order]
        offsets = offsets[order]
        if remote_pts[-1] > remote_pts[0]:
            return ts_remote + np.interp(ts_remote, remote_pts, offsets)
        return ts_remote + float(np.median(offsets))

    def flush_segment(self) -> dict[str, Any]:
        """原子切出当前阶段数据并清空阶段缓存，返回数组与本段质控摘要（绝不丢样本）。"""
        with self._lock:
            data = np.vstack(self._chunks) if self._chunks else np.empty((0, 0), dtype=np.float32)
            ts_remote = np.concatenate(self._ts_remote) if self._ts_remote else np.empty((0,), dtype=np.float64)
            tc_arr = np.asarray(self._tc_samples, dtype=np.float64) if self._tc_samples else np.empty((0, 2), dtype=np.float64)
            seg_drops = self._seg_counter_drops
            self._chunks.clear()
            self._ts_remote.clear()
            self._seg_counter_drops = 0
            if len(self._tc_samples) > 2:
                self._tc_samples = self._tc_samples[-2:]

        ts_local = self._map_to_local(ts_remote, tc_arr)
        qc: dict[str, Any] = {
            "n_samples": int(len(ts_local)),
            "shape": list(data.shape),
            "has_counter": self.counter_col is not None,
            "counter_drops": int(seg_drops),
            "ref_count": len(self.ref_cols),
            "bip_count": len(self.bip_cols),
        }
        if self.counter_col is not None and data.ndim == 2 and data.shape[0] > 0 and data.shape[1] > self.counter_col:
            qc["counter_start"] = int(round(float(data[0, self.counter_col])))
            qc["counter_end"] = int(round(float(data[-1, self.counter_col])))
        if len(ts_local) >= 1:
            qc["t_local_start"] = float(ts_local[0])
            qc["t_local_end"] = float(ts_local[-1])
        if len(ts_remote) >= 2:
            dur = float(ts_remote[-1] - ts_remote[0])
            qc["duration_s"] = round(dur, 4)
            qc["eff_fs_hz"] = round((len(ts_remote) - 1) / max(dur, 1e-9), 3)
        if len(tc_arr) >= 1:
            qc["time_correction_mean_s"] = round(float(np.mean(tc_arr[:, 1])), 6)
            qc["time_correction_std_ms"] = round(float(np.std(tc_arr[:, 1]) * 1000.0), 4)
        return {
            "data": data,
            "ts_remote": ts_remote,
            "ts_local": ts_local,
            "tc_samples": tc_arr,
            "qc": qc,
        }

    def get_live_status(self) -> dict[str, Any]:
        age_s = (pylsl.local_clock() - self.last_chunk_lsl) if self.last_chunk_lsl > 0 else 999.0
        # eego 1.11 实测按 1024 样本/包（~2.05s）推送，存活阈值放宽至 5.0s 避免假红灯
        alive = self.connected and age_s < 5.0
        return {
            "connected": self.connected,
            "alive": alive,
            "status_msg": self.status_msg,
            "total_samples": self.total_samples,
            "total_drops": self.total_counter_drops,
            "ch_total": int(self.stream_info.get("channel_count", 0)),
            "ref_count": len(self.ref_cols),
            "bip_count": len(self.bip_cols),
            "srate": float(self.stream_info.get("nominal_srate", 0.0)),
            "high_amp_ch": self.recent_high_amp_ch,
            "age_s": round(age_s, 2),
        }

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self.inlet is not None:
            try:
                self.inlet.close_stream()
            except Exception:
                pass
        self.connected = False


class LiveFnirsRecorder:
    """慧创 NirScan NDI V1.3.2 后台采集器（启动自动连 5566 + 全程不断链 + 分段切片落盘）。"""

    def __init__(self, fnirs_cfg: dict[str, Any], dll_dir: Path | None = None, explicit_ip: str | None = None, port: int | None = None) -> None:
        self.cfg = fnirs_cfg
        self.explicit_ip = explicit_ip
        self.port = int(port if port is not None else fnirs_cfg.get("port", DEFAULT_FNIRS_PORT))
        self.sat_threshold = float(fnirs_cfg.get("saturation_threshold", 1799.0))
        self.dll_dir = dll_dir or resolve_dll_dir(None)
        self.System, self.ndi_ns, self.TcpDataClient, self.has_conc = load_ndi_assembly(self.dll_dir)

        self.client: Any = None
        self.ip = ""
        self.version = ""
        self.connected = False
        self.stream_ready = False
        self.status_msg = "未连接"

        self.connected_evt = threading.Event()
        self.closed_evt = threading.Event()
        self.sd_evt = threading.Event()
        self.first_frame_evt = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        self.sd_info: dict[str, Any] = {}
        self.data_errors: list[tuple[float, int, str]] = []
        self._frames: list[np.ndarray] = []
        self._marks: list[np.ndarray] = []
        self._times: list[np.ndarray] = []
        self._recv_lsl: list[np.ndarray] = []
        self._recent_mark_edges: list[tuple[int, float, float]] = []  # (decoded_code, fnirs_time_s, recv_lsl_ts)
        self._last_decoded_mark = 0

        self.total_frames = 0
        self.last_frame_lsl = 0.0
        self.last_fnirs_time = float("nan")
        self.est_fs_hz = 0.0
        self.last_sat_channels = 0
        self.n_optical_cols = 0

    def _attach_handlers(self, client: Any) -> None:
        client.OnConnect += self._on_connect
        client.OnClose += self._on_close
        client.OnDataError += self._on_error
        client.OnSDReceive += self._on_sd
        client.OnDataReceive += self._on_data

    def _on_connect(self, _s: Any, _e: Any) -> None:
        self.connected_evt.set()

    def _on_close(self, _s: Any, ev: Any) -> None:
        if not self.connected_evt.is_set():
            return
        self.closed_evt.set()
        self.connected = False
        self.status_msg = f"TCP 已断开 (err={getattr(ev, 'errorCode', '?')})"

    def _on_error(self, _s: Any, ev: Any) -> None:
        code = int(getattr(ev, "errorCode", -1))
        msg = str(getattr(ev, "errorMessage", ""))
        self.data_errors.append((pylsl.local_clock(), code, msg))

    def _on_sd(self, _s: Any, _e: Any) -> None:
        self.sd_evt.set()

    def _on_data(self, _s: Any, _e: Any) -> None:
        self.first_frame_evt.set()

    def connect(self, auto_discover: bool | None = None, wait_connect_sec: float | None = None) -> bool:
        self.status_msg = f"正在自动连接 NirScan 端口 {self.port}..."
        w_sec = float(wait_connect_sec if wait_connect_sec is not None else self.cfg.get("wait_connect_sec", 20.0))
        client, ip, port = auto_connect_ndi(
            self.System,
            self.ndi_ns,
            self.TcpDataClient,
            explicit_ip=self.explicit_ip,
            port=self.port,
            connect_timeout=float(self.cfg.get("connect_timeout_s", 3.5)),
            auto_discover=auto_discover,
            wait_connect_sec=w_sec,
            attach_handlers=self._attach_handlers,
        )
        self.client = client
        self.ip = ip
        self.port = port
        self.version = str(client.GetVersion())
        self.connected = True
        self.status_msg = f"已连 {ip}:{port} (NDI v{self.version})，等待 NirScan 点『开始采集』"
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="live-fnirs-ndi", daemon=True)
        self._thread.start()
        return True

    def _capture_sd(self) -> None:
        if self.client is None or self.sd_info:
            return
        try:
            ok_sd, sd_net = self.client.GetSDData(None)
            if not ok_sd or sd_net is None:
                return
            lam = [float(x) for x in sd_net.Lambda] if sd_net.Lambda is not None else []
            ml = _dotnet_2d_to_numpy(sd_net.measList)
            sdm = _dotnet_2d_to_numpy(sd_net.sdMappingList)
            src = _dotnet_2d_to_numpy(sd_net.SrcPos)
            det = _dotnet_2d_to_numpy(sd_net.DetPos)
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
        except Exception:
            pass

    def _loop(self) -> None:
        prev_t_tail: float | None = None
        while not self._stop.is_set():
            try:
                if self.sd_evt.is_set() and not self.sd_info:
                    self._capture_sd()
                if self.client is None:
                    time.sleep(0.05)
                    continue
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
                        fd = _dotnet_2d_to_numpy(fd_net)
                        mk = _dotnet_1d_to_numpy(mk_net)
                        tm = _dotnet_1d_to_numpy(t_net)
                        if fd is not None and mk is not None and tm is not None and len(tm) > 0:
                            r_arr = np.full(len(tm), recv_ts, dtype=np.float64)
                            sat_cnt = int(np.sum(fd[-1] >= self.sat_threshold))
                            # 估算实时采样率
                            fs_est = self.est_fs_hz
                            if len(tm) >= 2 and (tm[-1] - tm[0]) > 1e-6:
                                fs_est = (len(tm) - 1) / float(tm[-1] - tm[0])
                            elif prev_t_tail is not None and (tm[0] - prev_t_tail) > 1e-6:
                                fs_est = 1.0 / float(tm[0] - prev_t_tail)
                            prev_t_tail = float(tm[-1])

                            new_edges: list[tuple[int, float, float]] = []
                            for i in range(len(mk)):
                                dec = decode_ndi_mark(mk[i])
                                if dec != 0 and dec != self._last_decoded_mark:
                                    new_edges.append((dec, float(tm[i]), recv_ts))
                                self._last_decoded_mark = dec

                            with self._lock:
                                self._frames.append(fd.astype(np.float32))
                                self._marks.append(mk)
                                self._times.append(tm)
                                self._recv_lsl.append(r_arr)
                                if new_edges:
                                    self._recent_mark_edges.extend(new_edges)
                                    if len(self._recent_mark_edges) > 256:
                                        self._recent_mark_edges = self._recent_mark_edges[-256:]
                                self.total_frames += len(tm)
                                self.last_frame_lsl = recv_ts
                                self.last_fnirs_time = float(tm[-1])
                                self.est_fs_hz = fs_est
                                self.last_sat_channels = sat_cnt
                                self.n_optical_cols = int(fd.shape[1])
                                if not self.stream_ready:
                                    self.stream_ready = True
                                    self.status_msg = f"采集流在线 ({self.ip}:{self.port}, {fd.shape[1]}列, {fs_est:.1f}Hz)"
            except Exception as exc:
                self.data_errors.append((pylsl.local_clock(), -99, f"poll: {exc}"))
            time.sleep(0.03)

    def send_mark(self, code: int) -> tuple[float, float, float]:
        t_b = pylsl.local_clock()
        p0 = time.perf_counter()
        if self.client is not None and self.connected:
            self.client.SendMark(int(code))
        send_ms = (time.perf_counter() - p0) * 1000.0
        t_a = pylsl.local_clock()
        return t_b, t_a, send_ms

    def lookup_echo(self, code: int, since_lsl: float) -> tuple[float | None, float | None]:
        """查找某个刚发出事件码在 fNIRS 实时流中回显的 (fnirs_device_time_s, recv_lsl_ts)。"""
        with self._lock:
            for dec, ft, rl in self._recent_mark_edges:
                if dec == code and rl >= since_lsl - 0.1:
                    return ft, rl
        return None, None

    def clear_segment_buffer(self) -> None:
        """兼容保留（已弃用：为保证全程零丢帧，请使用 flush_segment() 切出保存）。"""
        self.flush_segment()

    def flush_segment(self) -> dict[str, Any]:
        with self._lock:
            fd = np.vstack(self._frames) if self._frames else np.empty((0, 0), dtype=np.float32)
            mk = np.concatenate(self._marks) if self._marks else np.empty((0,), dtype=np.float64)
            tm = np.concatenate(self._times) if self._times else np.empty((0,), dtype=np.float64)
            rl = np.concatenate(self._recv_lsl) if self._recv_lsl else np.empty((0,), dtype=np.float64)
            self._frames.clear()
            self._marks.clear()
            self._times.clear()
            self._recv_lsl.clear()

        sat_ch = int(np.sum(np.median(fd, axis=0) >= self.sat_threshold)) if fd.ndim == 2 and fd.shape[0] > 0 else 0
        qc: dict[str, Any] = {
            "n_frames": int(len(tm)),
            "shape": list(fd.shape),
            "data_error_count": len(self.data_errors),
            "sat_channels": sat_ch,
            "total_cols": int(fd.shape[1]) if fd.ndim == 2 else 0,
            "unique_marks_decoded": sorted({decode_ndi_mark(v) for v in mk if decode_ndi_mark(v) != 0}),
        }
        if len(tm) >= 1:
            qc["device_time_start_s"] = round(float(tm[0]), 4)
            qc["device_time_end_s"] = round(float(tm[-1]), 4)
        if len(rl) >= 1:
            qc["recv_lsl_start"] = float(rl[0])
            qc["recv_lsl_end"] = float(rl[-1])
        if len(tm) >= 2:
            dur = float(tm[-1] - tm[0])
            qc["device_duration_s"] = round(dur, 4)
            qc["eff_fs_hz"] = round((len(tm) - 1) / max(dur, 1e-9), 3)
        return {
            "frame_data": fd,
            "mark": mk,
            "fnirs_time": tm,
            "recv_lsl_ts": rl,
            "sd_info": self.sd_info,
            "qc": qc,
        }

    def get_live_status(self) -> dict[str, Any]:
        age_s = (pylsl.local_clock() - self.last_frame_lsl) if self.last_frame_lsl > 0 else 999.0
        alive = self.connected and self.stream_ready and age_s < 3.0
        return {
            "connected": self.connected,
            "stream_ready": self.stream_ready,
            "alive": alive,
            "status_msg": self.status_msg,
            "endpoint": f"{self.ip}:{self.port}" if self.ip else f":{self.port}",
            "total_frames": self.total_frames,
            "fs_hz": round(self.est_fs_hz, 2),
            "errors": len(self.data_errors),
            "sat_channels": self.last_sat_channels,
            "total_cols": self.n_optical_cols,
            "age_s": round(age_s, 2),
        }

    def stop(self) -> None:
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
        self.connected = False


class MockFnirsRecorder:
    """本机模拟 fNIRS 11Hz 实时光强采集器（供 --mode mock 完整验证落盘、打标回显与饱和统计）。"""

    def __init__(self, sat_threshold: float = 1799.0) -> None:
        self.sat_threshold = sat_threshold
        self.connected = False
        self.stream_ready = False
        self.status_msg = "模拟 fNIRS 未启动"
        self.ip = "127.0.0.1"
        self.port = 5566
        self.version = "1.3.2-mock"
        self.sd_info = {
            "nSrcs": 10,
            "nDets": 8,
            "lambda_nm": [730.0, 808.0, 850.0],
            "meas_list_shape": [54, 4],
        }
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._frames: list[np.ndarray] = []
        self._marks: list[np.ndarray] = []
        self._times: list[np.ndarray] = []
        self._recv_lsl: list[np.ndarray] = []
        self._pending_marks: list[int] = []
        self._recent_mark_edges: list[tuple[int, float, float]] = []
        self.received_marks: list[int] = []
        self.total_frames = 0
        self.last_frame_lsl = 0.0
        self.last_fnirs_time = 0.0
        self.est_fs_hz = 11.0
        self.last_sat_channels = 2
        self.n_optical_cols = 54
        self.data_errors: list[tuple[float, int, str]] = []

    def connect(self, **_kwargs: Any) -> bool:
        self.connected = True
        self.stream_ready = True
        self.status_msg = "模拟 fNIRS 在线 (11.0 Hz, 54列)"
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mock-fnirs", daemon=True)
        self._thread.start()
        return True

    def _loop(self) -> None:
        fs = 11.0
        t0 = time.perf_counter()
        idx = 0
        while not self._stop.is_set():
            target = t0 + (idx + 1) / fs
            dt_w = target - time.perf_counter()
            if dt_w > 0:
                time.sleep(min(dt_w, 0.05))
            now_lsl = pylsl.local_clock()
            ft = idx / fs
            row = np.full((1, 54), 600.0, dtype=np.float32) + np.random.normal(0, 1.5, (1, 54)).astype(np.float32)
            row[0, :2] = 1800.0  # 模拟 2 列饱和用于验证告警统计
            with self._lock:
                mk_code = self._pending_marks.pop(0) if self._pending_marks else 0
                raw_mk = float(mk_code << 8)  # 模拟真实 NirScan V1.2.5 高字节编码
                self._frames.append(row)
                self._marks.append(np.array([raw_mk], dtype=np.float64))
                self._times.append(np.array([ft], dtype=np.float64))
                self._recv_lsl.append(np.array([now_lsl], dtype=np.float64))
                if mk_code != 0:
                    self._recent_mark_edges.append((mk_code, ft, now_lsl))
                self.total_frames += 1
                self.last_frame_lsl = now_lsl
                self.last_fnirs_time = ft
            idx += 1

    def send_mark(self, code: int) -> tuple[float, float, float]:
        t_b = pylsl.local_clock()
        with self._lock:
            self._pending_marks.append(int(code))
            self.received_marks.append(int(code))
        t_a = pylsl.local_clock()
        return t_b, t_a, 0.15

    def lookup_echo(self, code: int, since_lsl: float) -> tuple[float | None, float | None]:
        with self._lock:
            for dec, ft, rl in self._recent_mark_edges:
                if dec == code and rl >= since_lsl - 0.1:
                    return ft, rl
        return None, None

    def clear_segment_buffer(self) -> None:
        self.flush_segment()

    def flush_segment(self) -> dict[str, Any]:
        with self._lock:
            fd = np.vstack(self._frames) if self._frames else np.empty((0, 0), dtype=np.float32)
            mk = np.concatenate(self._marks) if self._marks else np.empty((0,), dtype=np.float64)
            tm = np.concatenate(self._times) if self._times else np.empty((0,), dtype=np.float64)
            rl = np.concatenate(self._recv_lsl) if self._recv_lsl else np.empty((0,), dtype=np.float64)
            self._frames.clear()
            self._marks.clear()
            self._times.clear()
            self._recv_lsl.clear()
        sat_ch = int(np.sum(np.median(fd, axis=0) >= self.sat_threshold)) if fd.ndim == 2 and fd.shape[0] > 0 else 0
        qc: dict[str, Any] = {
            "n_frames": int(len(tm)),
            "shape": list(fd.shape),
            "data_error_count": 0,
            "sat_channels": sat_ch,
            "total_cols": int(fd.shape[1]) if fd.ndim == 2 else 0,
            "unique_marks_decoded": sorted({decode_ndi_mark(v) for v in mk if decode_ndi_mark(v) != 0}),
            "eff_fs_hz": 11.0 if len(tm) >= 2 else 0.0,
        }
        if len(tm) >= 1:
            qc["device_time_start_s"] = round(float(tm[0]), 4)
            qc["device_time_end_s"] = round(float(tm[-1]), 4)
        if len(rl) >= 1:
            qc["recv_lsl_start"] = float(rl[0])
            qc["recv_lsl_end"] = float(rl[-1])
        if len(tm) >= 2:
            qc["device_duration_s"] = round(float(tm[-1] - tm[0]), 4)
        return {"frame_data": fd, "mark": mk, "fnirs_time": tm, "recv_lsl_ts": rl, "sd_info": self.sd_info, "qc": qc}

    def get_live_status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "stream_ready": self.stream_ready,
            "alive": self.connected,
            "status_msg": self.status_msg,
            "endpoint": "127.0.0.1:5566 (mock)",
            "total_frames": self.total_frames,
            "fs_hz": 11.0,
            "errors": 0,
            "sat_channels": self.last_sat_channels,
            "total_cols": 54,
            "age_s": 0.05,
        }

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.connected = False


class MockEegOutlet:
    """模拟 EE-225 90 通道（64 ref + 24 BIP + trigger + counter）500 Hz LSL 推流器。"""

    def __init__(self, name: str = "MOCK_EE225_90CH", n_ref: int = 64, n_bip: int = 24) -> None:
        self.name = name
        self.n_ref = n_ref
        self.n_bip = n_bip
        self.n_ch = n_ref + n_bip + 2
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._outlet: pylsl.StreamOutlet | None = None

    def start(self) -> None:
        info = pylsl.StreamInfo(self.name, "EEG", self.n_ch, 500.0, "float32", "mock_ee225_bip24")
        chs = info.desc().append_child("channels")
        for i in range(self.n_ref):
            c = chs.append_child("channel")
            c.append_child_value("index", str(i))
            c.append_child_value("label", f"EEG{i+1}")
            c.append_child_value("unit", "V")
            c.append_child_value("type", "ref")
        for j in range(self.n_bip):
            c = chs.append_child("channel")
            c.append_child_value("index", str(self.n_ref + j))
            c.append_child_value("label", f"BIP{j+1}")
            c.append_child_value("unit", "V")
            c.append_child_value("type", "bip")
        ct = chs.append_child("channel")
        ct.append_child_value("index", str(self.n_ref + self.n_bip))
        ct.append_child_value("type", "trigger")
        cc = chs.append_child("channel")
        cc.append_child_value("index", str(self.n_ref + self.n_bip + 1))
        cc.append_child_value("type", "counter")
        self._outlet = pylsl.StreamOutlet(info, chunk_size=25)
        self._thread = threading.Thread(target=self._run, name="mock-eeg-outlet", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        assert self._outlet is not None
        fs = 500.0
        chunk_n = 25
        counter = 10000
        t0 = pylsl.local_clock()
        pushed = 0
        while not self._stop.is_set():
            target = t0 + (pushed + chunk_n) / fs
            w = target - pylsl.local_clock()
            if w > 0:
                time.sleep(min(w, 0.04))
            arr = np.random.normal(0, 1.5e-5, (chunk_n, self.n_ch)).astype(np.float32)
            idx = np.arange(counter, counter + chunk_n, dtype=np.float32)
            arr[:, -2] = 0.0
            arr[:, -1] = idx
            ts_last = t0 + (pushed + chunk_n - 1) / fs
            self._outlet.push_chunk(arr.tolist(), timestamp=ts_last)
            counter += chunk_n
            pushed += chunk_n

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class DualModalSessionManager:
    """统一管理整场采集：双路后台流 + 事件打标 + 分段即时落盘 + CSV 实时写盘。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        session_dir: Path,
        subject_id: str,
        session_id: str,
        mode: str = "live",
        fnirs_ip: str | None = None,
        eeg_hostname: str | None = None,
        eeg_station_label: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.session_dir = session_dir
        self.segments_dir = session_dir / "segments"
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self.subject_id = subject_id
        self.session_id = session_id
        self.mode = mode  # live / mock / demo
        self.fnirs_ip = fnirs_ip
        self.eeg_hostname = (eeg_hostname.strip() or None) if eeg_hostname else None
        self.eeg_station_label = eeg_station_label or self.eeg_hostname or "EEG 主机"

        self.t_exp_origin = time.perf_counter()
        self._event_seq = 0
        self._mock_eeg_outlet: MockEegOutlet | None = None
        self.eeg: LiveEegRecorder | None = None
        self.fnirs: LiveFnirsRecorder | MockFnirsRecorder | None = None

        mk_info = pylsl.StreamInfo("MI_Experiment_Markers", "Markers", 1, pylsl.IRREGULAR_RATE, "string", f"mi_exp_{subject_id}")
        self.marker_outlet = pylsl.StreamOutlet(mk_info)

        self.events_csv = session_dir / "events.csv"
        self.trials_csv = session_dir / "trials.csv"
        self.ratings_csv = session_dir / "run_ratings.csv"
        self.segments_index_path = session_dir / "segments_index.json"
        self._segment_order = 0
        self._segments_index: list[dict[str, Any]] = []
        self._trial_rows: list[dict[str, Any]] = []
        self._init_csv_files()
        self._write_segments_index()

    def _init_csv_files(self) -> None:
        with self.events_csv.open("w", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=EVENTS_CSV_FIELDS).writeheader()
        with self.trials_csv.open("w", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=TRIALS_CSV_FIELDS).writeheader()
        with self.ratings_csv.open("w", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=RUN_RATINGS_FIELDS).writeheader()

    def connect_devices_async(self, stop_flag: threading.Event | None = None) -> tuple[threading.Thread, dict[str, Any]]:
        """在后台线程中自动连接 NirScan 5566 与选定 EEG 主机（eego LSL），供 GUI 等待屏实时轮询状态。"""
        state: dict[str, Any] = {"done": False, "error": None}

        def _worker() -> None:
            try:
                if self.mode == "demo":
                    state["done"] = True
                    return
                if self.mode == "mock":
                    self._mock_eeg_outlet = MockEegOutlet()
                    self._mock_eeg_outlet.start()
                    time.sleep(0.3)
                    eeg_cfg = dict(self.cfg["eeg"])
                    eeg_cfg["stream_name"] = self._mock_eeg_outlet.name
                    eeg_cfg["hostname"] = None
                    eeg_cfg["station_label"] = "模拟 EEG"
                    self.fnirs = MockFnirsRecorder(sat_threshold=float(self.cfg["fnirs"].get("saturation_threshold", 1799.0)))
                    self.fnirs.connect()
                    self.eeg = LiveEegRecorder(eeg_cfg)
                    if not self.eeg.connect(wait_sec=5.0, stop_flag=stop_flag):
                        raise RuntimeError("模拟 EEG LSL 流连接失败")
                    self._save_channel_meta()
                    state["done"] = True
                    return

                # live 模式：步骤 1 启动即自动直连 NirScan 5566（保护单连接槽位）
                self.fnirs = LiveFnirsRecorder(self.cfg["fnirs"], explicit_ip=self.fnirs_ip)
                self.fnirs.connect(
                    wait_connect_sec=float(self.cfg["fnirs"].get("wait_connect_sec", 20.0)),
                )
                # 步骤 2 自动连接选定 EEG 主机 eego LSL 全通道（含 BIP）
                eeg_cfg = dict(self.cfg["eeg"])
                eeg_cfg["hostname"] = self.eeg_hostname
                eeg_cfg["station_label"] = self.eeg_station_label
                self.eeg = LiveEegRecorder(eeg_cfg)
                ok_eeg = self.eeg.connect(
                    wait_sec=float(eeg_cfg.get("wait_eeg_sec", 120.0)),
                    stop_flag=stop_flag,
                )
                if not ok_eeg:
                    raise RuntimeError(self.eeg.status_msg)
                self._save_channel_meta()
                state["done"] = True
            except Exception as exc:
                state["error"] = str(exc)
                state["done"] = True

        th = threading.Thread(target=_worker, name="connect-devices", daemon=True)
        th.start()
        return th, state

    def _save_channel_meta(self) -> None:
        if self.eeg is None:
            return
        meta = {
            "stream_info": self.eeg.stream_info,
            "channels": self.eeg.channels_meta,
        }
        (self.session_dir / "eeg_channels.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def get_live_status(self) -> dict[str, Any]:
        if self.mode == "demo":
            return {
                "mode": "demo",
                "ready_to_start": True,
                "eeg": {"connected": True, "alive": True, "status_msg": "纯演示模式（未连真机）", "total_samples": 0, "total_drops": 0, "ch_total": 0, "ref_count": 0, "bip_count": 0, "srate": 0.0, "high_amp_ch": 0},
                "fnirs": {"connected": True, "stream_ready": True, "alive": True, "status_msg": "纯演示模式（未连真机）", "endpoint": "demo", "total_frames": 0, "fs_hz": 0.0, "errors": 0, "sat_channels": 0, "total_cols": 0},
            }
        eeg_st = self.eeg.get_live_status() if self.eeg is not None else {"connected": False, "alive": False, "status_msg": "等待连接 EEG...", "total_samples": 0, "total_drops": 0, "ch_total": 0, "ref_count": 0, "bip_count": 0, "srate": 0.0, "high_amp_ch": 0}
        fn_st = self.fnirs.get_live_status() if self.fnirs is not None else {"connected": False, "stream_ready": False, "alive": False, "status_msg": "正在连接 NirScan 5566...", "endpoint": ":5566", "total_frames": 0, "fs_hz": 0.0, "errors": 0, "sat_channels": 0, "total_cols": 0}
        return {
            "mode": self.mode,
            "ready_to_start": bool(eeg_st["connected"] and fn_st["connected"] and fn_st["stream_ready"]),
            "eeg": eeg_st,
            "fnirs": fn_st,
        }

    def begin_stage(self, next_stage_name: str, gap_type: str = "gap") -> dict[str, Any] | None:
        """进入正式阶段前，将此前等待/指导语/休息期间积累的缓冲切出并独立落盘（绝不丢弃任何样本）。"""
        gap_stage = f"gap_before_{next_stage_name}"
        return self.save_segment(
            gap_stage,
            segment_type=gap_type,
            related_stage=next_stage_name,
            skip_if_empty=True,
        )

    def send_event(
        self,
        code: int,
        event_name: str,
        stage: str,
        run_id: str = "",
        trial_id: int | str = "",
        mi_class: str = "",
    ) -> dict[str, Any]:
        """同步发出 LSL Marker + NirScan SendMark，并即时落盘到 events.csv。"""
        self._event_seq += 1
        wall_iso = dt.datetime.now().isoformat(timespec="milliseconds")
        t_exp = time.perf_counter() - self.t_exp_origin

        if self.fnirs is not None and self.mode != "demo":
            t_b, t_a, send_ms = self.fnirs.send_mark(code)
            fn_dev_t = self.fnirs.last_fnirs_time
            fn_recv_lsl = self.fnirs.last_frame_lsl
        else:
            t_b = pylsl.local_clock()
            t_a = t_b
            send_ms = 0.0
            fn_dev_t = float("nan")
            fn_recv_lsl = float("nan")

        t_mid = 0.5 * (t_b + t_a)
        self.marker_outlet.push_sample([f"{code}:{event_name}:{stage}"], timestamp=t_mid)

        row = {
            "seq": self._event_seq,
            "stage": stage,
            "run_id": run_id,
            "trial_id": trial_id,
            "mi_class": mi_class,
            "event_name": event_name,
            "code": int(code),
            "wall_iso": wall_iso,
            "t_exp_s": round(t_exp, 6),
            "t_lsl_before": round(t_b, 6),
            "t_lsl_mid": round(t_mid, 6),
            "t_lsl_after": round(t_a, 6),
            "ndi_send_ms": round(send_ms, 3),
            "fnirs_latest_dev_time_s": "" if np.isnan(fn_dev_t) else round(float(fn_dev_t), 4),
            "fnirs_latest_recv_lsl": "" if (np.isnan(fn_recv_lsl) or fn_recv_lsl <= 0) else round(float(fn_recv_lsl), 6),
        }
        with self.events_csv.open("a", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=EVENTS_CSV_FIELDS).writerow(row)
        return row

    def lookup_fnirs_echo(self, code: int, since_lsl: float) -> tuple[str, str]:
        if self.fnirs is None or self.mode == "demo":
            return "", ""
        ft, rl = self.fnirs.lookup_echo(code, since_lsl)
        return ("" if ft is None else f"{ft:.4f}"), ("" if rl is None else f"{rl:.6f}")

    def record_trial(self, row: dict[str, Any]) -> None:
        full_row = {k: row.get(k, "") for k in TRIALS_CSV_FIELDS}
        self._trial_rows.append(full_row)
        with self.trials_csv.open("a", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=TRIALS_CSV_FIELDS).writerow(full_row)

    def update_run_ratings(
        self,
        run_id: str,
        fatigue_score: int | str,
        clarity_score: int | str,
        seg_qc: dict[str, Any] | None = None,
        notes: str = "",
        dir_acc_scores: dict[str, int | str] | None = None,
    ) -> None:
        """回填当前 Run 所有试次的疲劳度、动觉清晰度与四方向主观准确率自评，并写入 run_ratings.csv。"""
        acc = dir_acc_scores or {}
        acc_ul = acc.get("UL", "")
        acc_dl = acc.get("DL", "")
        acc_ur = acc.get("UR", "")
        acc_dr = acc.get("DR", "")
        acc_vals = [float(v) for v in (acc_ul, acc_dl, acc_ur, acc_dr) if str(v).strip() != ""]
        acc_mean: float | str = round(sum(acc_vals) / len(acc_vals), 2) if acc_vals else ""

        for r in self._trial_rows:
            if str(r.get("Run_ID")) == str(run_id):
                r["Fatigue_Score"] = fatigue_score
                r["MI_Clarity_Score"] = clarity_score
                mi_cls = str(r.get("MI_Class") or "")
                if mi_cls in acc and str(acc[mi_cls]).strip() != "":
                    r["Self_Acc_Score"] = acc[mi_cls]
        with self.trials_csv.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=TRIALS_CSV_FIELDS)
            w.writeheader()
            w.writerows(self._trial_rows)

        eeg_qc = (seg_qc or {}).get("eeg", {})
        fn_qc = (seg_qc or {}).get("fnirs", {})
        rating_row = {
            "Subject_ID": self.subject_id,
            "Session_ID": self.session_id,
            "Run_ID": run_id,
            "Completed_At": dt.datetime.now().isoformat(timespec="seconds"),
            "Fatigue_Score": fatigue_score,
            "MI_Clarity_Score": clarity_score,
            "Acc_UL": acc_ul,
            "Acc_DL": acc_dl,
            "Acc_UR": acc_ur,
            "Acc_DR": acc_dr,
            "Acc_Mean": acc_mean,
            "EEG_Samples": eeg_qc.get("n_samples", ""),
            "EEG_Counter_Drops": eeg_qc.get("counter_drops", ""),
            "fNIRS_Frames": fn_qc.get("n_frames", ""),
            "fNIRS_Errors": fn_qc.get("data_error_count", ""),
            "fNIRS_Sat_Channels": fn_qc.get("sat_channels", ""),
            "Notes": notes,
        }
        with self.ratings_csv.open("a", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=RUN_RATINGS_FIELDS).writerow(rating_row)

    def _write_segments_index(self) -> None:
        """更新 segments_index.json，记录全部分段的顺序、类型、起止时间戳与跨段连续性核验。"""
        total_eeg = 0
        total_eeg_drops = 0
        eeg_c_start: int | None = None
        eeg_c_end: int | None = None
        prev_c_end: int | None = None
        counter_continuous = True
        boundary_gaps: list[dict[str, Any]] = []

        total_fnirs = 0
        fn_t_start: float | None = None
        fn_t_end: float | None = None

        for entry in self._segments_index:
            eqc = entry.get("eeg") or {}
            n_e = int(eqc.get("n_samples", 0))
            total_eeg += n_e
            total_eeg_drops += int(eqc.get("counter_drops", 0))
            if n_e > 0 and "counter_start" in eqc and "counter_end" in eqc:
                cs = int(eqc["counter_start"])
                ce = int(eqc["counter_end"])
                if eeg_c_start is None:
                    eeg_c_start = cs
                eeg_c_end = ce
                if prev_c_end is not None and cs != prev_c_end + 1:
                    counter_continuous = False
                    boundary_gaps.append(
                        {
                            "before_segment": entry["segment_id"],
                            "expected_counter": prev_c_end + 1,
                            "actual_counter": cs,
                            "delta": cs - prev_c_end,
                        }
                    )
                prev_c_end = ce

            fqc = entry.get("fnirs") or {}
            n_f = int(fqc.get("n_frames", 0))
            total_fnirs += n_f
            if n_f > 0 and "device_time_start_s" in fqc and "device_time_end_s" in fqc:
                if fn_t_start is None:
                    fn_t_start = float(fqc["device_time_start_s"])
                fn_t_end = float(fqc["device_time_end_s"])

        if eeg_c_start is None:
            counter_continuous_val: bool | None = None
        else:
            counter_continuous_val = False if total_eeg_drops > 0 else counter_continuous

        payload = {
            "schema_version": "1.0",
            "subject_id": self.subject_id,
            "session_id": self.session_id,
            "mode": self.mode,
            "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "continuity_summary": {
                "total_segments": len(self._segments_index),
                "formal_segments": sum(1 for e in self._segments_index if e.get("segment_type") == "formal"),
                "gap_segments": sum(1 for e in self._segments_index if e.get("segment_type") != "formal"),
                "total_eeg_samples": total_eeg,
                "total_eeg_counter_drops": total_eeg_drops,
                "eeg_counter_start": eeg_c_start,
                "eeg_counter_end": eeg_c_end,
                "eeg_counter_continuous": counter_continuous_val,
                "eeg_boundary_gaps": boundary_gaps,
                "total_fnirs_frames": total_fnirs,
                "fnirs_time_start_s": fn_t_start,
                "fnirs_time_end_s": fn_t_end,
            },
            "segments": self._segments_index,
        }
        self.segments_index_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def save_segment(
        self,
        stage_name: str,
        segment_type: str = "formal",
        related_stage: str | None = None,
        skip_if_empty: bool = False,
    ) -> dict[str, Any] | None:
        """原子切出当前缓冲的双路原始数据并按全局序号即时落盘，同时更新 segments_index.json。"""
        eeg_seg = self.eeg.flush_segment() if (self.mode != "demo" and self.eeg is not None) else None
        fn_seg = self.fnirs.flush_segment() if (self.mode != "demo" and self.fnirs is not None) else None

        n_eeg = int(eeg_seg["qc"].get("n_samples", 0)) if eeg_seg is not None else 0
        n_fn = int(fn_seg["qc"].get("n_frames", 0)) if fn_seg is not None else 0
        if skip_if_empty and n_eeg == 0 and n_fn == 0:
            return None

        self._segment_order += 1
        seg_id = f"{self._segment_order:03d}_{stage_name}"
        saved_at = dt.datetime.now().isoformat(timespec="seconds")

        seg_qc: dict[str, Any] = {
            "order": self._segment_order,
            "segment_id": seg_id,
            "stage": stage_name,
            "segment_type": segment_type,
            "related_stage": related_stage or stage_name,
            "saved_at": saved_at,
            "mode": self.mode,
            "eeg": eeg_seg["qc"] if eeg_seg is not None else {},
            "fnirs": fn_seg["qc"] if fn_seg is not None else {},
        }

        eeg_rel = ""
        fn_rel = ""
        if eeg_seg is not None:
            eeg_rel = f"segments/{seg_id}_eeg.npz"
            np.savez_compressed(
                self.session_dir / eeg_rel,
                data=eeg_seg["data"],
                ts_remote=eeg_seg["ts_remote"],
                ts_local=eeg_seg["ts_local"],
                tc_samples=eeg_seg["tc_samples"],
            )
        if fn_seg is not None:
            fn_rel = f"segments/{seg_id}_fnirs.npz"
            sd = fn_seg.get("sd_info") or {}
            np.savez_compressed(
                self.session_dir / fn_rel,
                frame_data=fn_seg["frame_data"],
                mark=fn_seg["mark"],
                fnirs_time=fn_seg["fnirs_time"],
                recv_lsl_ts=fn_seg["recv_lsl_ts"],
                lambda_nm=np.asarray(sd.get("lambda_nm", []), dtype=np.float64),
                meas_list=sd.get("meas_list") if isinstance(sd.get("meas_list"), np.ndarray) else np.empty((0, 0)),
                sd_mapping_list=sd.get("sd_mapping_list") if isinstance(sd.get("sd_mapping_list"), np.ndarray) else np.empty((0, 0)),
                src_pos=sd.get("src_pos") if isinstance(sd.get("src_pos"), np.ndarray) else np.empty((0, 0)),
                det_pos=sd.get("det_pos") if isinstance(sd.get("det_pos"), np.ndarray) else np.empty((0, 0)),
            )

        qc_rel = f"segments/{seg_id}_qc.json"
        (self.session_dir / qc_rel).write_text(
            json.dumps(seg_qc, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        self._segments_index.append(
            {
                "order": self._segment_order,
                "segment_id": seg_id,
                "stage": stage_name,
                "segment_type": segment_type,
                "related_stage": related_stage or stage_name,
                "saved_at": saved_at,
                "eeg_file": eeg_rel,
                "fnirs_file": fn_rel,
                "qc_file": qc_rel,
                "eeg": seg_qc["eeg"],
                "fnirs": seg_qc["fnirs"],
            }
        )
        self._write_segments_index()
        return seg_qc

    def shutdown(self, tail_stage_name: str = "gap_tail_after_session") -> None:
        """先停止采集线程，再将最后残留的所有样本切出落盘，确保全程 0 样本丢弃。"""
        if self.eeg is not None:
            self.eeg.stop()
        if self.fnirs is not None:
            self.fnirs.stop()
        try:
            self.save_segment(
                tail_stage_name,
                segment_type="gap",
                related_stage="session_end",
                skip_if_empty=True,
            )
        except Exception:
            pass
        if self._mock_eeg_outlet is not None:
            self._mock_eeg_outlet.stop()
