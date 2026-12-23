#!/usr/bin/env python3
"""四方向运动感觉想象（MI）同步 EEG-fNIRS 正式视觉刺激与采集程序。

用法：
  # 1) 图形界面启动（推荐：含一键预设、三层可调参数、选屏、断点续采与真机/演示切换）
  python -X utf8 self_dataset_acq/software/mi_acquisition_app.py

  # 2) 命令行快速端到端自测（跳过弹窗、自动模拟 90ch EEG + 11Hz fNIRS 走完快速演示版）
  python -X utf8 self_dataset_acq/software/mi_acquisition_app.py --no-gui --mode mock --preset quick_demo --auto-advance --windowed
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pygame

SOFTWARE_DIR = Path(__file__).resolve().parent
if str(SOFTWARE_DIR) not in sys.path:
    sys.path.insert(0, str(SOFTWARE_DIR))

from dual_recorder import DualModalSessionManager  # noqa: E402
from protocol_engine import (  # noqa: E402
    EogStepSpec,
    TrialSpec,
    build_eog_sequence,
    build_trial_specs,
    create_session_dir,
    estimate_session_minutes,
    get_preset_params,
    load_full_config,
    parse_float_list,
    sanitize_session_id,
    sanitize_subject_id,
    save_full_config,
)


class ExperimentAborted(Exception):
    """主试主动按 ESC 安全退出异常。"""


def _detect_displays() -> list[tuple[int, int]]:
    try:
        pygame.display.init()
        sizes = list(pygame.display.get_desktop_sizes())
        pygame.display.quit()
        if sizes:
            return sizes
    except Exception:
        pass
    return [(1920, 1080)]


def _load_zh_font(size: int, bold: bool = False) -> pygame.font.Font:
    win_fonts = [
        Path(r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\simsun.ttc"),
    ]
    for fp in win_fonts:
        if fp.is_file():
            try:
                return pygame.font.Font(str(fp), size)
            except Exception:
                pass
    return pygame.font.SysFont("Microsoft YaHei,SimHei,Arial", size, bold=bold)


class GentleSoundEngine:
    """用 NumPy 实时合成无爆音的柔和提示音（不依赖外部 wav 文件）。"""

    def __init__(self, audio_cfg: dict[str, Any], muted: bool = False) -> None:
        self.enabled = bool(audio_cfg.get("enabled", True)) and not muted
        self.sample_rate = int(audio_cfg.get("sample_rate", 44100))
        self.volume = float(audio_cfg.get("volume", 0.25))
        self.ec_start_hz = float(audio_cfg.get("ec_start_hz", 440.0))
        self.ec_end_hz = float(audio_cfg.get("ec_end_hz", 528.0))
        self.duration_s = float(audio_cfg.get("duration_s", 0.35))
        self._ready = False
        self._snd_start: pygame.mixer.Sound | None = None
        self._snd_end: pygame.mixer.Sound | None = None

        if self.enabled:
            try:
                pygame.mixer.init(frequency=self.sample_rate, size=-16, channels=2, buffer=512)
                self._snd_start = self._make_tone([(self.ec_start_hz, self.duration_s)])
                self._snd_end = self._make_tone([(self.ec_end_hz, 0.22), (0.0, 0.08), (self.ec_end_hz * 1.12, 0.28)])
                self._ready = True
            except Exception:
                self._ready = False

    def _make_tone(self, segs: list[tuple[float, float]]) -> pygame.mixer.Sound:
        parts: list[np.ndarray] = []
        sr = self.sample_rate
        for freq, dur in segs:
            n = max(1, int(sr * dur))
            if freq <= 0:
                parts.append(np.zeros(n, dtype=np.float32))
            else:
                t = np.arange(n, dtype=np.float32) / sr
                wave = np.sin(2.0 * np.pi * freq * t)
                fade = min(int(sr * 0.04), n // 3)
                if fade > 1:
                    ramp = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade, dtype=np.float32)))
                    wave[:fade] *= ramp
                    wave[-fade:] *= ramp[::-1]
                parts.append(wave * self.volume)
        mono = np.concatenate(parts)
        pcm = np.clip(mono * 32767.0, -32767, 32767).astype(np.int16)
        stereo = np.column_stack([pcm, pcm])
        return pygame.sndarray.make_sound(stereo)

    def play_ec_start(self) -> None:
        if self._ready and self._snd_start is not None:
            try:
                self._snd_start.play()
            except Exception:
                pass

    def play_ec_end(self) -> None:
        if self._ready and self._snd_end is not None:
            try:
                self._snd_end.play()
            except Exception:
                pass

    def close(self) -> None:
        if self._ready:
            try:
                pygame.mixer.quit()
            except Exception:
                pass


def launch_config_dialog(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """三层结构 Tkinter 启动配置弹窗：5 秒上手 + 可展开全参数调参。"""
    import tkinter as tk
    from tkinter import messagebox, ttk

    displays = _detect_displays()
    root = tk.Tk()
    root.title("四方向运动感觉想象 EEG-fNIRS 同步采集启动配置")
    root.resizable(False, False)

    # 居中显示弹窗
    root.update_idletasks()
    result: dict[str, Any] | None = None

    preset_keys = list(cfg["presets"].keys())
    preset_labels = [cfg["presets"][k]["label"] for k in preset_keys]
    label_to_key = dict(zip(preset_labels, preset_keys))
    default_key = cfg.get("default_preset", preset_keys[0])
    if default_key not in preset_keys:
        default_key = preset_keys[0]

    mode_map = {
        "真机双模态采集（自动连 NirScan 5566 + EEG LSL）": "live",
        "本机模拟自测（90ch EEG + 11Hz fNIRS，无真机验收）": "mock",
        "纯视觉演示模式（不连任何设备）": "demo",
    }
    mode_labels = list(mode_map.keys())
    display_labels = [f"屏幕 {i+1} ({w}×{h})" for i, (w, h) in enumerate(displays)]

    eeg_stations = list(cfg.get("eeg", {}).get("stations") or [])
    if not eeg_stations:
        eeg_stations = [
            {
                "key": "desktop_2p73h8h",
                "label": "新 EEG 主机（DESKTOP-2P73H8H / eego 1.11）",
                "hostname": "DESKTOP-2P73H8H",
            },
            {
                "key": "dell_68d7qf9",
                "label": "Dell 笔记本（DESKTOP-68D7QF9 / eego 1.9.1）",
                "hostname": "DESKTOP-68D7QF9",
            },
            {
                "key": "auto",
                "label": "自动匹配（任意在线 eego LSL 流）",
                "hostname": None,
            },
        ]
    station_labels = [str(s["label"]) for s in eeg_stations]
    station_by_label = {str(s["label"]): s for s in eeg_stations}
    default_station_key = str(cfg.get("eeg", {}).get("default_station") or eeg_stations[0]["key"])
    default_station = next((s for s in eeg_stations if s.get("key") == default_station_key), eeg_stations[0])

    # ---- 变量绑定 ----
    var_sub = tk.StringVar(value="sub-01")
    var_ses = tk.StringVar(value="ses-01")
    var_mode = tk.StringVar(value=mode_labels[0])
    var_eeg_station = tk.StringVar(value=str(default_station["label"]))
    var_preset = tk.StringVar(value=cfg["presets"][default_key]["label"])
    var_start_run = tk.IntVar(value=1)
    var_display = tk.StringVar(value=display_labels[-1])  # 若插副屏默认选最后一块屏，单屏则屏幕 1
    var_fullscreen = tk.BooleanVar(value=bool(cfg.get("visual", {}).get("fullscreen_default", True)))
    var_mute = tk.BooleanVar(value=not bool(cfg.get("audio", {}).get("enabled", True)))
    var_fnirs_ip = tk.StringVar(value="")

    # 阶段开关
    var_st_eo = tk.BooleanVar(value=True)
    var_st_ec = tk.BooleanVar(value=True)
    var_st_eog = tk.BooleanVar(value=True)
    var_st_prac = tk.BooleanVar(value=True)
    var_st_runs = tk.BooleanVar(value=True)

    # 第二层可调参数变量
    var_eo_s = tk.StringVar()
    var_ec_s = tk.StringVar()
    var_base_s = tk.StringVar()
    var_cue_s = tk.StringVar()
    var_mi_s = tk.StringVar()
    var_quiet_s = tk.StringVar()
    var_iti_list = tk.StringVar()
    var_break_s = tk.StringVar()
    var_prac_n = tk.StringVar()
    var_n_runs = tk.StringVar()
    var_trials_run = tk.StringVar()
    var_mb_size = tk.StringVar()
    var_max_consec = tk.StringVar()
    var_eog_blinks = tk.StringVar()
    var_est_label = tk.StringVar(value="")

    current_eog_cfg: dict[str, Any] = {}

    def apply_preset_to_vars(key: str) -> None:
        nonlocal current_eog_cfg
        p = get_preset_params(cfg, key)
        st = p["stages"]
        tm = p["timing"]
        sc = p["structure"]
        current_eog_cfg = copy.deepcopy(p["eog"])
        var_st_eo.set(bool(st.get("resting_eo", True)))
        var_st_ec.set(bool(st.get("resting_ec", True)))
        var_st_eog.set(bool(st.get("eog_calib", True)))
        var_st_prac.set(bool(st.get("practice", True)))
        var_st_runs.set(bool(st.get("formal_runs", True)))
        var_eo_s.set(str(tm["resting_eo_s"]))
        var_ec_s.set(str(tm["resting_ec_s"]))
        var_base_s.set(str(tm["baseline_s"]))
        var_cue_s.set(str(tm["cue_s"]))
        var_mi_s.set(str(tm["mi_s"]))
        var_quiet_s.set(str(tm.get("rest_quiet_buffer_s", 2.5)))
        var_iti_list.set(",".join(str(int(x) if float(x).is_integer() else x) for x in tm["rest_iti_choices_s"]))
        var_break_s.set(str(tm["min_run_break_s"]))
        var_prac_n.set(str(sc["practice_trials"]))
        var_n_runs.set(str(sc["n_runs"]))
        var_trials_run.set(str(sc["trials_per_run"]))
        var_mb_size.set(str(sc["microblock_size"]))
        var_max_consec.set(str(sc["max_consecutive_same"]))
        var_eog_blinks.set(str(current_eog_cfg.get("blink_count", 6)))
        var_start_run.set(1)
        update_estimate()

    def read_params_from_vars() -> dict[str, Any]:
        eog_c = copy.deepcopy(current_eog_cfg)
        eog_c["blink_count"] = max(1, int(var_eog_blinks.get().strip()))
        params = {
            "label": var_preset.get(),
            "stages": {
                "resting_eo": bool(var_st_eo.get()),
                "resting_ec": bool(var_st_ec.get()),
                "eog_calib": bool(var_st_eog.get()),
                "practice": bool(var_st_prac.get()),
                "formal_runs": bool(var_st_runs.get()),
            },
            "timing": {
                "resting_eo_s": max(1.0, float(var_eo_s.get().strip())),
                "resting_ec_s": max(1.0, float(var_ec_s.get().strip())),
                "baseline_s": max(0.2, float(var_base_s.get().strip())),
                "cue_s": max(0.2, float(var_cue_s.get().strip())),
                "mi_s": max(0.5, float(var_mi_s.get().strip())),
                "rest_quiet_buffer_s": max(0.0, float(var_quiet_s.get().strip())),
                "rest_iti_choices_s": parse_float_list(var_iti_list.get()),
                "min_run_break_s": max(0.0, float(var_break_s.get().strip())),
            },
            "eog": eog_c,
            "structure": {
                "practice_trials": int(var_prac_n.get().strip()),
                "n_runs": max(1, int(var_n_runs.get().strip())),
                "trials_per_run": int(var_trials_run.get().strip()),
                "microblock_size": int(var_mb_size.get().strip()),
                "max_consecutive_same": max(1, int(var_max_consec.get().strip())),
            },
        }
        if params["stages"]["practice"] and (params["structure"]["practice_trials"] <= 0 or params["structure"]["practice_trials"] % 4 != 0):
            raise ValueError("练习试次数必须是 4 的正整数倍（例如 4 或 8）。")
        if params["stages"]["formal_runs"] and (params["structure"]["trials_per_run"] <= 0 or params["structure"]["trials_per_run"] % 4 != 0):
            raise ValueError("每 Run 试次数必须是 4 的正整数倍（例如 4、12、24）。")
        if params["structure"]["microblock_size"] <= 0 or params["structure"]["microblock_size"] % 4 != 0:
            raise ValueError("微块大小必须是 4 的正整数倍（例如 4 或 8）。")
        return params

    def update_estimate(*_args: Any) -> None:
        try:
            p = read_params_from_vars()
            mins = estimate_session_minutes(p, start_run=max(1, int(var_start_run.get())))
            var_est_label.set(f"预计总耗时：约 {mins:.1f} 分钟（静默缓冲已包含在总 Rest 内，设为 0 即原版）")
        except Exception:
            var_est_label.set("参数填写有误，请检查数字格式（试次数须为 4 的倍数）")

    # ---- 主布局 ----
    pad = {"padx": 8, "pady": 4}
    frm = ttk.Frame(root, padding=14)
    frm.grid(row=0, column=0, sticky="nsew")

    ttk.Label(frm, text="四方向运动感觉想象 EEG-fNIRS 同步采集", font=("Microsoft YaHei", 13, "bold")).grid(
        row=0, column=0, columnspan=4, sticky="w", pady=(0, 8)
    )

    # 第一层：基本信息
    lf_basic = ttk.LabelFrame(frm, text="1. 基本信息与实验预设", padding=10)
    lf_basic.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 8))

    ttk.Label(lf_basic, text="被试匿名编号:").grid(row=0, column=0, sticky="e", **pad)
    ttk.Entry(lf_basic, textvariable=var_sub, width=16).grid(row=0, column=1, sticky="w", **pad)
    ttk.Label(lf_basic, text="Session 编号:").grid(row=0, column=2, sticky="e", **pad)
    ttk.Entry(lf_basic, textvariable=var_ses, width=16).grid(row=0, column=3, sticky="w", **pad)

    ttk.Label(lf_basic, text="运行模式:").grid(row=1, column=0, sticky="e", **pad)
    cb_mode = ttk.Combobox(lf_basic, textvariable=var_mode, values=mode_labels, state="readonly", width=48)
    cb_mode.grid(row=1, column=1, columnspan=3, sticky="w", **pad)

    ttk.Label(lf_basic, text="EEG 采集主机:").grid(row=2, column=0, sticky="e", **pad)
    cb_eeg = ttk.Combobox(lf_basic, textvariable=var_eeg_station, values=station_labels, state="readonly", width=48)
    cb_eeg.grid(row=2, column=1, columnspan=3, sticky="w", **pad)

    ttk.Label(lf_basic, text="实验预设方案:").grid(row=3, column=0, sticky="e", **pad)
    cb_preset = ttk.Combobox(lf_basic, textvariable=var_preset, values=preset_labels, state="readonly", width=48)
    cb_preset.grid(row=3, column=1, columnspan=3, sticky="w", **pad)
    cb_preset.bind("<<ComboboxSelected>>", lambda _e: apply_preset_to_vars(label_to_key[var_preset.get()]))

    ttk.Label(lf_basic, text="刺激显示器:").grid(row=4, column=0, sticky="e", **pad)
    ttk.Combobox(lf_basic, textvariable=var_display, values=display_labels, state="readonly", width=22).grid(
        row=4, column=1, sticky="w", **pad
    )
    opt_bar = ttk.Frame(lf_basic)
    opt_bar.grid(row=4, column=2, columnspan=2, sticky="w", **pad)
    ttk.Checkbutton(opt_bar, text="全屏呈现", variable=var_fullscreen).pack(side="left", padx=(0, 12))
    ttk.Checkbutton(opt_bar, text="静音", variable=var_mute).pack(side="left")

    # 阶段开关与断点续采
    lf_stages = ttk.LabelFrame(frm, text="2. 流程阶段勾选与断点续采", padding=10)
    lf_stages.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 8))

    st_row = ttk.Frame(lf_stages)
    st_row.grid(row=0, column=0, columnspan=4, sticky="w")
    for text, var in [
        ("睁眼静息", var_st_eo),
        ("闭眼静息", var_st_ec),
        ("EOG校准(约1分钟,可选)", var_st_eog),
        ("练习试次", var_st_prac),
        ("正式Run", var_st_runs),
    ]:
        ttk.Checkbutton(st_row, text=text, variable=var, command=update_estimate).pack(side="left", padx=(0, 12))

    res_row = ttk.Frame(lf_stages)
    res_row.grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
    ttk.Label(res_row, text="从第几个 Run 开始（断点续采）:").pack(side="left")
    sp_run = ttk.Spinbox(res_row, from_=1, to=20, textvariable=var_start_run, width=5, command=update_estimate)
    sp_run.pack(side="left", padx=(6, 18))
    ttk.Label(res_row, text="fNIRS IP(留空自动连5566):").pack(side="left")
    ttk.Entry(res_row, textvariable=var_fnirs_ip, width=16).pack(side="left", padx=(6, 0))

    ttk.Label(frm, textvariable=var_est_label, foreground="#1f6b43").grid(
        row=3, column=0, columnspan=4, sticky="w", pady=(0, 6)
    )

    # 第二层：可折叠高级参数区
    adv_open = tk.BooleanVar(value=False)
    lf_adv = ttk.LabelFrame(frm, text="3. 自定义时序与试次参数（所有数字可调）", padding=10)

    def toggle_adv() -> None:
        if adv_open.get():
            lf_adv.grid_remove()
            adv_open.set(False)
            btn_adv.config(text="▼ 展开自定义实验参数（Baseline / Cue / MI / 静默缓冲 / Run 数等）")
        else:
            lf_adv.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(0, 8))
            adv_open.set(True)
            btn_adv.config(text="▲ 收起自定义实验参数")

    btn_adv = ttk.Button(
        frm,
        text="▼ 展开自定义实验参数（Baseline / Cue / MI / 静默缓冲 / Run 数等）",
        command=toggle_adv,
    )
    btn_adv.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(0, 6))

    adv_fields = [
        ("Baseline 十字(秒):", var_base_s, "Cue 箭头(秒):", var_cue_s),
        ("MI 想象(秒):", var_mi_s, "Rest 静默缓冲(秒,0=关):", var_quiet_s),
        ("Rest 随机列表(秒):", var_iti_list, "Run 间最少休息(秒):", var_break_s),
        ("睁眼静息(秒):", var_eo_s, "闭眼静息(秒):", var_ec_s),
        ("正式 Run 数:", var_n_runs, "每 Run 试次数(4倍数):", var_trials_run),
        ("练习试次数(4倍数):", var_prac_n, "微块大小(4倍数):", var_mb_size),
        ("同向最多连出次:", var_max_consec, "EOG 眨眼次数:", var_eog_blinks),
    ]
    for r_idx, (l1, v1, l2, v2) in enumerate(adv_fields):
        ttk.Label(lf_adv, text=l1).grid(row=r_idx, column=0, sticky="e", padx=6, pady=3)
        e1 = ttk.Entry(lf_adv, textvariable=v1, width=16)
        e1.grid(row=r_idx, column=1, sticky="w", padx=6, pady=3)
        e1.bind("<FocusOut>", update_estimate)
        ttk.Label(lf_adv, text=l2).grid(row=r_idx, column=2, sticky="e", padx=6, pady=3)
        e2 = ttk.Entry(lf_adv, textvariable=v2, width=16)
        e2.grid(row=r_idx, column=3, sticky="w", padx=6, pady=3)
        e2.bind("<FocusOut>", update_estimate)

    def on_save_preset() -> None:
        try:
            params = read_params_from_vars()
            pkey = label_to_key[var_preset.get()]
            cfg["presets"][pkey]["stages"] = params["stages"]
            cfg["presets"][pkey]["timing"] = params["timing"]
            cfg["presets"][pkey]["eog"] = params["eog"]
            cfg["presets"][pkey]["structure"] = params["structure"]
            save_full_config(cfg)
            update_estimate()
            messagebox.showinfo("已保存", f"已将当前参数保存回预设『{pkey}』的配置文件。")
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))

    def on_restore_std() -> None:
        var_preset.set(cfg["presets"]["standard_4s_10_12"]["label"])
        apply_preset_to_vars("standard_4s_10_12")

    adv_btns = ttk.Frame(lf_adv)
    adv_btns.grid(row=len(adv_fields), column=0, columnspan=4, sticky="e", pady=(6, 0))
    ttk.Button(adv_btns, text="恢复方案标准默认值", command=on_restore_std).pack(side="left", padx=6)
    ttk.Button(adv_btns, text="保存为该预设默认值", command=on_save_preset).pack(side="left")

    # 底部启动按钮
    def on_start() -> None:
        nonlocal result
        try:
            sub_id = sanitize_subject_id(var_sub.get())
            ses_id = sanitize_session_id(var_ses.get())
            params = read_params_from_vars()
            start_run = max(1, int(var_start_run.get()))
            if params["stages"]["formal_runs"] and start_run > params["structure"]["n_runs"]:
                raise ValueError(f"起始 Run ({start_run}) 不能大于总 Run 数 ({params['structure']['n_runs']})。")
            disp_idx = display_labels.index(var_display.get())
            sel_station = station_by_label.get(var_eeg_station.get(), default_station)
            result = {
                "subject_id": sub_id,
                "session_id": ses_id,
                "mode": mode_map[var_mode.get()],
                "eeg_station_key": str(sel_station.get("key") or "auto"),
                "eeg_hostname": sel_station.get("hostname"),
                "eeg_station_label": str(sel_station.get("label") or "EEG 主机"),
                "preset_key": label_to_key[var_preset.get()],
                "params": params,
                "start_run": start_run,
                "display_index": disp_idx,
                "fullscreen": bool(var_fullscreen.get()),
                "muted": bool(var_mute.get()),
                "fnirs_ip": var_fnirs_ip.get().strip() or None,
            }
            root.destroy()
        except Exception as exc:
            messagebox.showerror("配置有误", str(exc))

    btn_bar = ttk.Frame(frm)
    btn_bar.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(8, 0))
    ttk.Label(btn_bar, text="快捷键：Space 继续 | P 暂停 | ESC 安全退出保存", foreground="#555555").pack(side="left")
    ttk.Button(btn_bar, text="取消", command=root.destroy).pack(side="right", padx=(6, 0))
    ttk.Button(btn_bar, text="启动实验（自动连 5566）", command=on_start).pack(side="right")

    apply_preset_to_vars(default_key)
    root.mainloop()
    return result


class StimulusRunner:
    """pygame 全屏/窗口化刺激呈现与双模态同步编排器。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        launch_opts: dict[str, Any],
        session_dir: Path,
        recorder: DualModalSessionManager,
        auto_advance: bool = False,
    ) -> None:
        self.cfg = cfg
        self.opts = launch_opts
        self.params = launch_opts["params"]
        self.triggers = cfg["triggers"]
        self.vis = cfg["visual"]
        self.session_dir = session_dir
        self.rec = recorder
        self.auto_advance = auto_advance

        pygame.init()
        self.sound = GentleSoundEngine(cfg.get("audio", {}), muted=bool(launch_opts.get("muted", False)))

        disp_idx = int(launch_opts.get("display_index", 0))
        if launch_opts.get("fullscreen", True):
            try:
                self.screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN, display=disp_idx)
            except Exception:
                self.screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
        else:
            w, h = self.vis.get("windowed_size", [1280, 760])
            try:
                self.screen = pygame.display.set_mode((int(w), int(h)), display=disp_idx)
            except Exception:
                self.screen = pygame.display.set_mode((int(w), int(h)))
        pygame.display.set_caption(f"MI EEG-fNIRS 采集 | {launch_opts['subject_id']} / {launch_opts['session_id']}")
        pygame.mouse.set_visible(not bool(launch_opts.get("fullscreen", True)))

        self.w, self.h = self.screen.get_size()
        self.cx, self.cy = self.w // 2, self.h // 2
        self.clock = pygame.time.Clock()

        self.bg = tuple(self.vis["bg_rgb"])
        self.fg = tuple(self.vis["fg_rgb"])
        self.muted = tuple(self.vis["muted_rgb"])
        self.accent = tuple(self.vis["accent_rgb"])
        self.warn = tuple(self.vis["warn_rgb"])
        self.err = tuple(self.vis["error_rgb"])
        self.quiet_dot_rgb = tuple(self.vis.get("quiet_dot_rgb", [110, 110, 110]))

        self.f_title = _load_zh_font(42, bold=True)
        self.f_body = _load_zh_font(28, bold=False)
        self.f_small = _load_zh_font(21, bold=False)
        self.f_big = _load_zh_font(56, bold=True)

        self.current_stage = "init"

    # ---- 基础绘图原语 ----
    def _blit_center_lines(
        self,
        lines: list[tuple[str, pygame.font.Font, tuple[int, int, int]]],
        y_center: int | None = None,
        line_gap: int = 16,
    ) -> None:
        surfs = [font.render(txt, True, col) for txt, font, col in lines]
        total_h = sum(s.get_height() for s in surfs) + line_gap * max(0, len(surfs) - 1)
        y = (self.cy if y_center is None else y_center) - total_h // 2
        for s in surfs:
            self.screen.blit(s, (self.cx - s.get_width() // 2, y))
            y += s.get_height() + line_gap

    def draw_fixation_cross(self) -> None:
        self.screen.fill(self.bg)
        arm = int(self.vis.get("cross_arm_px", 28))
        th = int(self.vis.get("cross_thickness_px", 4))
        pygame.draw.line(self.screen, self.fg, (self.cx - arm, self.cy), (self.cx + arm, self.cy), th)
        pygame.draw.line(self.screen, self.fg, (self.cx, self.cy - arm), (self.cx, self.cy + arm), th)
        pygame.display.flip()

    def draw_mi_dot(self, quiet: bool = False) -> None:
        """MI 阶段（四类像素级完全一致）与 Rest 前段静默缓冲暗圆点。"""
        self.screen.fill(self.bg)
        r = int(self.vis.get("quiet_dot_radius_px", 10) if quiet else self.vis.get("mi_dot_radius_px", 14))
        col = self.quiet_dot_rgb if quiet else self.fg
        pygame.draw.circle(self.screen, col, (self.cx, self.cy), r)
        pygame.display.flip()

    def draw_direction_arrow(self, direction: str) -> None:
        """屏幕正中央四方向对称旋转箭头：位置、尺寸、线宽、面积与亮度完全一致。"""
        self.screen.fill(self.bg)
        L = float(self.vis.get("arrow_length_px", 96))
        sw = float(self.vis.get("arrow_shaft_width_px", 10))
        hl = float(self.vis.get("arrow_head_length_px", 30))
        hw = float(self.vis.get("arrow_head_width_px", 28))

        # 指向 +x 的对称箭头轮廓（以几何中心 (0, 0) 为旋转原点）
        x_tail = -L / 2.0
        x_tip = L / 2.0
        x_neck = x_tip - hl
        poly_local = [
            (x_tail, -sw / 2.0),
            (x_neck, -sw / 2.0),
            (x_neck, -hw / 2.0),
            (x_tip, 0.0),
            (x_neck, hw / 2.0),
            (x_neck, sw / 2.0),
            (x_tail, sw / 2.0),
        ]
        # 屏幕坐标系 y 向下：UR=-45°, UL=-135°, DL=+135°, DR=+45°
        angle_deg = {"UR": -45.0, "UL": -135.0, "DL": 135.0, "DR": 45.0}[direction]
        rad = math.radians(angle_deg)
        ca, sa = math.cos(rad), math.sin(rad)
        pts = [(round(self.cx + x * ca - y * sa), round(self.cy + x * sa + y * ca)) for x, y in poly_local]
        pygame.draw.polygon(self.screen, self.fg, pts)
        pygame.display.flip()

    def draw_rest_active(self) -> None:
        self.screen.fill(self.bg)
        self._blit_center_lines([("请放松休息（可眨眼）", self.f_body, self.muted)])
        pygame.display.flip()

    def draw_eog_target(self, action: str, show_target: bool) -> None:
        self.screen.fill(self.bg)
        r_c = 6
        pygame.draw.circle(self.screen, self.muted, (self.cx, self.cy), r_c)
        if not show_target:
            pygame.display.flip()
            return
        if action == "blink":
            pygame.draw.circle(self.screen, self.accent, (self.cx, self.cy), int(self.vis.get("eog_target_radius_px", 14)), 3)
            self._blit_center_lines([("自然眨眼一次", self.f_small, self.fg)], y_center=self.cy + 58)
            pygame.display.flip()
            return

        ratio = float(self.vis.get("eog_target_offset_ratio", 0.36))
        dx = int(self.w * ratio)
        dy = int(self.h * ratio)
        offsets = {
            "up": (0, -dy),
            "down": (0, dy),
            "left": (-dx, 0),
            "right": (dx, 0),
            "ul": (-dx, -dy),
            "dl": (-dx, dy),
            "ur": (dx, -dy),
            "dr": (dx, dy),
        }
        ox, oy = offsets[action]
        pygame.draw.circle(
            self.screen,
            self.accent,
            (self.cx + ox, self.cy + oy),
            int(self.vis.get("eog_target_radius_px", 14)),
        )
        pygame.display.flip()

    def _draw_status_badge(self, y_top: int) -> None:
        st = self.rec.get_live_status()
        eeg = st["eeg"]
        fn = st["fnirs"]
        e_col = self.accent if (eeg["alive"] and eeg["total_drops"] == 0) else (self.warn if eeg["connected"] else self.err)
        f_col = self.accent if (fn["alive"] and fn["errors"] == 0) else (self.warn if fn["connected"] else self.err)
        e_txt = (
            f"● EEG: {eeg['status_msg']} | 样本={eeg['total_samples']} | 丢样本={eeg['total_drops']} | "
            f"高幅告警通道={eeg['high_amp_ch']}"
        )
        f_txt = (
            f"● fNIRS: {fn['status_msg']} | 帧数={fn['total_frames']} | 错误={fn['errors']} | "
            f"饱和(>=1799)列={fn['sat_channels']}/{fn['total_cols']}"
        )
        s1 = self.f_small.render(e_txt, True, e_col)
        s2 = self.f_small.render(f_txt, True, f_col)
        self.screen.blit(s1, (self.cx - s1.get_width() // 2, y_top))
        self.screen.blit(s2, (self.cx - s2.get_width() // 2, y_top + 32))

    # ---- 热键、暂停与安全退出 ----
    def _confirm_exit(self) -> bool:
        snapshot = self.screen.copy()
        while True:
            self.screen.fill(self.bg)
            self._blit_center_lines(
                [
                    ("确定安全保存并退出实验？", self.f_title, self.warn),
                    ("按 Y 键：立即保存已采数据并安全断开设备", self.f_body, self.fg),
                    ("按 N 键 或 Space：返回继续实验", self.f_body, self.muted),
                ]
            )
            pygame.display.flip()
            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    return True
                if ev.type == pygame.KEYDOWN:
                    if ev.key == pygame.K_y:
                        return True
                    if ev.key in (pygame.K_n, pygame.K_SPACE, pygame.K_ESCAPE):
                        self.screen.blit(snapshot, (0, 0))
                        pygame.display.flip()
                        return False
            self.clock.tick(30)

    def _pause_loop(self) -> None:
        snapshot = self.screen.copy()
        self.rec.send_event(int(self.triggers["pause"]), "pause", self.current_stage)
        while True:
            self.screen.fill(self.bg)
            self._blit_center_lines(
                [
                    ("实验已暂停", self.f_title, self.warn),
                    ("按 P 键恢复继续  |  按 ESC 安全保存退出", self.f_body, self.fg),
                ]
            )
            self._draw_status_badge(self.h - 110)
            pygame.display.flip()
            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    raise ExperimentAborted("窗口关闭")
                if ev.type == pygame.KEYDOWN:
                    if ev.key == pygame.K_p:
                        self.rec.send_event(int(self.triggers["resume"]), "resume", self.current_stage)
                        self.screen.blit(snapshot, (0, 0))
                        pygame.display.flip()
                        return
                    if ev.key == pygame.K_ESCAPE and self._confirm_exit():
                        raise ExperimentAborted("主试按 ESC 退出")
            self.clock.tick(30)

    def wait_duration(self, duration_s: float) -> None:
        """精确单调时钟等待，期间支持 P 暂停（自动顺延计时）与 ESC 安全退出。"""
        remaining = max(0.0, float(duration_s))
        t_ref = time.perf_counter()
        while remaining > 0.0:
            now = time.perf_counter()
            remaining -= now - t_ref
            t_ref = now
            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    raise ExperimentAborted("窗口关闭")
                if ev.type == pygame.KEYDOWN:
                    if ev.key == pygame.K_p:
                        self._pause_loop()
                        t_ref = time.perf_counter()
                    elif ev.key == pygame.K_ESCAPE:
                        if self._confirm_exit():
                            raise ExperimentAborted("主试按 ESC 退出")
                        t_ref = time.perf_counter()
            if remaining > 0.008:
                time.sleep(min(0.006, remaining - 0.002))

    def wait_for_space(self, title: str, lines: list[str], show_status: bool = True) -> None:
        if self.auto_advance:
            self.screen.fill(self.bg)
            self._blit_center_lines([(title, self.f_title, self.fg)] + [(s, self.f_body, self.muted) for s in lines])
            if show_status:
                self._draw_status_badge(self.h - 110)
            pygame.display.flip()
            time.sleep(0.2)
            return

        while True:
            self.screen.fill(self.bg)
            items: list[tuple[str, pygame.font.Font, tuple[int, int, int]]] = [(title, self.f_title, self.fg)]
            for ln in lines:
                items.append((ln, self.f_body, self.muted))
            items.append(("主试确认后按 Space 继续  |  ESC 退出", self.f_small, self.accent))
            self._blit_center_lines(items, y_center=self.cy - 20)
            if show_status:
                self._draw_status_badge(self.h - 110)
            pygame.display.flip()

            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    raise ExperimentAborted("窗口关闭")
                if ev.type == pygame.KEYDOWN:
                    if ev.key == pygame.K_SPACE:
                        return
                    if ev.key == pygame.K_ESCAPE and self._confirm_exit():
                        raise ExperimentAborted("主试按 ESC 退出")
            self.clock.tick(30)

    # ---- 启动连接等待页 ----
    def wait_devices_ready(self) -> None:
        stop_evt = threading.Event()
        _, conn_state = self.rec.connect_devices_async(stop_flag=stop_evt)
        eeg_label = str(self.opts.get("eeg_station_label") or self.opts.get("eeg_hostname") or "EEG 主机")

        while True:
            st = self.rec.get_live_status()
            self.screen.fill(self.bg)
            if conn_state["error"]:
                self._blit_center_lines(
                    [
                        ("设备连接失败", self.f_title, self.err),
                        (str(conn_state["error"])[:90], self.f_small, self.fg),
                        (f"请检查 NirScan 5566 与 {eeg_label} 的 eego Acquire 后按 ESC 退出重开", self.f_small, self.muted),
                    ]
                )
            elif st["ready_to_start"]:
                self._blit_center_lines(
                    [
                        ("双模态设备已全部就绪！", self.f_title, self.accent),
                        (f"被试：{self.opts['subject_id']}  |  Session：{self.opts['session_id']}  |  模式：{self.opts['mode']}", self.f_body, self.fg),
                        ("按 Space 正式进入实验流程", self.f_body, self.accent),
                    ],
                    y_center=self.cy - 30,
                )
            else:
                tip = (
                    "fNIRS TCP 5566 已连上！请到 NirScan 电脑关闭弹窗并点击『开始采集』"
                    if st["fnirs"]["connected"] and not st["fnirs"]["stream_ready"]
                    else f"正在自动连接 NirScan TCP 5566 与 {eeg_label}..."
                )
                self._blit_center_lines(
                    [
                        ("正在准备双模态采集链路", self.f_title, self.fg),
                        (tip, self.f_body, self.warn),
                        ("（两台设备只需开启一次，整场实验保持不断链）", self.f_small, self.muted),
                    ],
                    y_center=self.cy - 30,
                )
            self._draw_status_badge(self.h - 110)
            pygame.display.flip()

            if self.auto_advance and st["ready_to_start"] and conn_state["done"]:
                time.sleep(0.3)
                return
            if self.auto_advance and conn_state["error"]:
                raise RuntimeError(conn_state["error"])

            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    stop_evt.set()
                    raise ExperimentAborted("窗口关闭")
                if ev.type == pygame.KEYDOWN:
                    if ev.key == pygame.K_SPACE and st["ready_to_start"]:
                        return
                    if ev.key == pygame.K_ESCAPE:
                        stop_evt.set()
                        raise ExperimentAborted("连接阶段按 ESC 取消")
            self.clock.tick(30)

    # ---- 各实验阶段执行 ----
    def run_resting_eo(self) -> None:
        self.current_stage = "resting_eo"
        dur = float(self.params["timing"]["resting_eo_s"])
        self.wait_for_space(
            f"第一阶段：睁眼静息（{dur:.0f} 秒）",
            ["请受试者放松身体、轻注视屏幕中央十字，减少头部晃动。"],
        )
        self.rec.begin_stage("resting_eo", gap_type="gap")
        self.draw_fixation_cross()
        self.rec.send_event(int(self.triggers["rest_eo_start"]), "rest_eo_start", "resting_eo")
        self.wait_duration(dur)
        self.rec.send_event(int(self.triggers["rest_eo_end"]), "rest_eo_end", "resting_eo")
        time.sleep(0.3)
        self.rec.save_segment("resting_eo", segment_type="formal")

    def run_resting_ec(self) -> None:
        self.current_stage = "resting_ec"
        dur = float(self.params["timing"]["resting_ec_s"])
        self.wait_for_space(
            f"第一阶段：闭眼静息（{dur:.0f} 秒）",
            ["请放松并闭眼；开始与结束时程序将各播放一声温和提示音。"],
        )
        self.rec.begin_stage("resting_ec", gap_type="gap")
        self.screen.fill(self.bg)
        self._blit_center_lines([("请保持闭眼放松...", self.f_body, self.muted)])
        pygame.display.flip()
        self.sound.play_ec_start()
        self.rec.send_event(int(self.triggers["rest_ec_start"]), "rest_ec_start", "resting_ec")
        self.wait_duration(dur)
        self.rec.send_event(int(self.triggers["rest_ec_end"]), "rest_ec_end", "resting_ec")
        self.sound.play_ec_end()
        time.sleep(0.3)
        self.rec.save_segment("resting_ec", segment_type="formal")
        self.wait_for_space("闭眼静息结束，请睁眼", ["请确认受试者已睁眼并准备好进入下一阶段。"])

    def run_eog_calibration(self) -> None:
        self.current_stage = "eog_calib"
        steps: list[EogStepSpec] = build_eog_sequence(self.params["eog"], self.triggers)
        est_s = sum(s.hold_s + s.return_s for s in steps)
        self.wait_for_space(
            f"可选校准：EOG 眼电校准（约 {est_s:.0f} 秒）",
            [
                "请保持头部不动，仅用眼睛跟随屏幕出现的绿色圆点或按提示自然眨眼；",
                "目标消失后请将视线自然回到中央小圆点。",
            ],
        )
        self.rec.begin_stage("eog_calib", gap_type="gap")
        self.rec.send_event(int(self.triggers["eog_start"]), "eog_start", "eog_calib")
        self.draw_eog_target("center", show_target=False)
        self.wait_duration(1.0)
        for step in steps:
            self.draw_eog_target(step.action, show_target=True)
            self.rec.send_event(
                step.trigger_code,
                f"eog_{step.action}",
                "eog_calib",
                trial_id=step.step_id,
                mi_class=step.action,
            )
            self.wait_duration(step.hold_s)
            self.draw_eog_target("center", show_target=False)
            self.wait_duration(step.return_s)
        self.rec.send_event(int(self.triggers["eog_end"]), "eog_end", "eog_calib")
        time.sleep(0.3)
        self.rec.save_segment("eog_calib", segment_type="formal")

    def _execute_trial_block(self, stage_name: str, run_id: str, trials: list[TrialSpec], is_practice: bool) -> dict[str, Any]:
        self.current_stage = stage_name
        self.rec.begin_stage(stage_name, gap_type="gap")
        start_code = int(self.triggers["practice_start"] if is_practice else self.triggers["run_start"])
        end_code = int(self.triggers["practice_end"] if is_practice else self.triggers["run_end"])
        self.rec.send_event(start_code, "practice_start" if is_practice else "run_start", stage_name, run_id=run_id)
        self.draw_fixation_cross()
        self.wait_duration(1.0)

        for tr in trials:
            # 1) Baseline (2s 中心十字)
            self.draw_fixation_cross()
            ev_base = self.rec.send_event(
                int(self.triggers["baseline_start"]),
                "baseline_start",
                stage_name,
                run_id=run_id,
                trial_id=tr.trial_id,
                mi_class=tr.mi_class,
            )
            self.wait_duration(tr.baseline_s)

            # 2) Cue (2s 中心旋转箭头)
            self.draw_direction_arrow(tr.mi_class)
            ev_cue = self.rec.send_event(
                tr.cue_trigger,
                f"cue_{tr.mi_class}",
                stage_name,
                run_id=run_id,
                trial_id=tr.trial_id,
                mi_class=tr.mi_class,
            )
            self.wait_duration(tr.cue_s)

            # 3) MI (4s 统一中心圆点，四类像素级完全一致)
            self.draw_mi_dot(quiet=False)
            ev_mi_on = self.rec.send_event(
                int(self.triggers["mi_start"]),
                "mi_start",
                stage_name,
                run_id=run_id,
                trial_id=tr.trial_id,
                mi_class=tr.mi_class,
            )
            self.wait_duration(tr.mi_s)

            # 4) MI End + Rest Start
            ev_mi_off = self.rec.send_event(
                int(self.triggers["mi_end"]),
                "mi_end",
                stage_name,
                run_id=run_id,
                trial_id=tr.trial_id,
                mi_class=tr.mi_class,
            )
            if tr.quiet_buffer_s > 0.0:
                self.draw_mi_dot(quiet=True)
            else:
                self.draw_rest_active()
            ev_rest_on = self.rec.send_event(
                int(self.triggers["rest_start"]),
                "rest_start",
                stage_name,
                run_id=run_id,
                trial_id=tr.trial_id,
                mi_class=tr.mi_class,
            )

            ev_rest_act: dict[str, Any] | None = None
            if tr.quiet_buffer_s > 0.0:
                self.wait_duration(tr.quiet_buffer_s)
                if tr.rest_active_s > 0.0:
                    self.draw_rest_active()
                    ev_rest_act = self.rec.send_event(
                        int(self.triggers["rest_active"]),
                        "rest_active",
                        stage_name,
                        run_id=run_id,
                        trial_id=tr.trial_id,
                        mi_class=tr.mi_class,
                    )
                    self.wait_duration(tr.rest_active_s)
            else:
                self.wait_duration(tr.iti_s)

            ev_rest_off = self.rec.send_event(
                int(self.triggers["rest_end"]),
                "rest_end",
                stage_name,
                run_id=run_id,
                trial_id=tr.trial_id,
                mi_class=tr.mi_class,
            )

            # 尝试读取 Cue 或 MI Start 在 fNIRS 实时流中已回显的精确设备时间戳（不以到达戳替代设备戳）
            fn_dev_ts, tcp_recv_ts = self.rec.lookup_fnirs_echo(int(self.triggers["mi_start"]), float(ev_mi_on["t_lsl_before"]))
            if not fn_dev_ts:
                fn_dev_ts = str(ev_mi_on.get("fnirs_latest_dev_time_s", ""))
                tcp_recv_ts = str(ev_mi_on.get("fnirs_latest_recv_lsl", ""))

            self.rec.record_trial(
                {
                    "Subject_ID": self.opts["subject_id"],
                    "Session_ID": self.opts["session_id"],
                    "Run_ID": run_id,
                    "Trial_ID": tr.trial_id,
                    "MI_Class": tr.mi_class,
                    "PsychoPy_Time": ev_base["t_exp_s"],
                    "Cue_Onset": ev_cue["t_exp_s"],
                    "MI_Onset": ev_mi_on["t_exp_s"],
                    "MI_Offset": ev_mi_off["t_exp_s"],
                    "Rest_Onset": ev_rest_on["t_exp_s"],
                    "Rest_Active_Onset": ev_rest_act["t_exp_s"] if ev_rest_act else ev_rest_on["t_exp_s"],
                    "Rest_Offset": ev_rest_off["t_exp_s"],
                    "ITI_Duration": tr.iti_s,
                    "Quiet_Buffer_Duration": tr.quiet_buffer_s,
                    "LSL_Marker_Timestamp": ev_mi_on["t_lsl_mid"],
                    "fNIRS_Device_Timestamp": fn_dev_ts,
                    "TCP_Receive_Timestamp": tcp_recv_ts,
                    "Fatigue_Score": "",
                    "MI_Clarity_Score": "",
                    "Self_Acc_Score": "",
                }
            )

        self.rec.send_event(end_code, "practice_end" if is_practice else "run_end", stage_name, run_id=run_id)
        time.sleep(0.5)  # 留尾窗确保最后一条 fNIRS mark 帧落入本段
        seg_qc = self.rec.save_segment(stage_name, segment_type="formal")
        return seg_qc or {}

    def run_practice(self) -> None:
        n_prac = int(self.params["structure"]["practice_trials"])
        trials = build_trial_specs(
            n_trials=n_prac,
            timing=self.params["timing"],
            triggers=self.triggers,
            microblock_size=min(n_prac, int(self.params["structure"]["microblock_size"])),
            max_consecutive=int(self.params["structure"]["max_consecutive_same"]),
        )
        self.wait_for_space(
            f"第二阶段：练习试次（共 {n_prac} 次，不计入正式数据）",
            [
                "看见中心十字时放松注视 → 看见方向箭头时记住方向 →",
                "箭头变成中心圆点后，持续想象右手向该方向伸展的肌肉发力感；",
                "圆点变暗时先保持不动，出现『请放松休息』再自由眨眼。",
            ],
        )
        self._execute_trial_block("practice", "practice", trials, is_practice=True)
        self.wait_for_space("练习阶段结束！", ["请与受试者确认动觉想象方式，准备好后按 Space 进入正式实验。"])

    def run_break_and_rating_screen(self, run_idx: int, total_runs: int, run_id: str, seg_qc: dict[str, Any]) -> None:
        """Run 间休息计时 + 双模态质控汇总 + 1–7 李克特主观打分（疲劳度、动觉清晰度与四方向主观准确率自评）。"""
        min_break = float(self.params["timing"]["min_run_break_s"])
        r_cfg = self.cfg.get("ratings", {})
        need_rating = bool(r_cfg.get("enabled", True))
        s_min = int(r_cfg.get("scale_min", 1))
        s_max = int(r_cfg.get("scale_max", 7))
        is_last = run_idx >= total_runs

        if self.auto_advance:
            time.sleep(0.25)  # 模拟短暂停留，验证 break_after_run 独立分段与连续性
            self.rec.update_run_ratings(
                run_id,
                2,
                6,
                seg_qc=seg_qc,
                notes="auto_advance",
                dir_acc_scores={"UL": 6, "DL": 5, "UR": 6, "DR": 5},
            )
            self.rec.save_segment(
                f"break_after_run_{run_idx:02d}",
                segment_type="break",
                related_stage=f"run_{run_idx:02d}",
                skip_if_empty=True,
            )
            return

        # 6 项有序打分：疲劳度、动觉清晰度 + 四方向主观准确率自评（UL / DL / UR / DR）
        score_keys = ["fatigue", "clarity", "UL", "DL", "UR", "DR"]
        scores: dict[str, int | None] = {k: None for k in score_keys}
        t0 = time.perf_counter()

        def _dir_acc_dict() -> dict[str, int | str]:
            return {k: (scores[k] if scores[k] is not None else "") for k in ("UL", "DL", "UR", "DR")}

        def _next_empty_key() -> str | None:
            for k in score_keys:
                if scores[k] is None:
                    return k
            return None

        eeg_qc = seg_qc.get("eeg", {})
        fn_qc = seg_qc.get("fnirs", {})
        qc_line = (
            f"本 Run 已即时落盘 | EEG: {eeg_qc.get('n_samples', 0)}样本, 丢包={eeg_qc.get('counter_drops', 0)} | "
            f"fNIRS: {fn_qc.get('n_frames', 0)}帧, 错误={fn_qc.get('data_error_count', 0)}, "
            f"饱和列={fn_qc.get('sat_channels', 0)}/{fn_qc.get('total_cols', 0)}"
        )

        while True:
            elapsed = time.perf_counter() - t0
            remain = max(0.0, min_break - elapsed)
            cur_key = _next_empty_key()
            all_rated = (not need_rating) or (cur_key is None)
            ready_next = (is_last or remain <= 0.0) and all_rated

            self.screen.fill(self.bg)
            title = f"Run {run_idx}/{total_runs} 已完成！" + ("（最后一组，打分后结束）" if is_last else "（Run 间休息与问卷打分）")
            lines: list[tuple[str, pygame.font.Font, tuple[int, int, int]]] = [
                (title, self.f_title, self.accent),
                (qc_line, self.f_small, self.fg),
            ]
            if not is_last:
                mm, ss = divmod(int(elapsed), 60)
                rm, rs = divmod(int(math.ceil(remain)), 60)
                if remain > 0:
                    lines.append((f"已休息 {mm:02d}:{ss:02d}  |  距离最少休息还剩 {rm:02d}:{rs:02d}（建议 3–5 分钟）", self.f_body, self.warn))
                else:
                    lines.append((f"已休息 {mm:02d}:{ss:02d}  |  已满足最少休息时间，检查完设备即可继续", self.f_body, self.accent))

            if need_rating:
                def _fmt(key: str) -> str:
                    if scores[key] is not None:
                        return f"[{scores[key]}]"
                    return "[▶按1-7]" if cur_key == key else "[待填]"

                f_col = self.accent if scores["fatigue"] is not None else (self.warn if cur_key == "fatigue" else self.fg)
                c_col = self.accent if scores["clarity"] is not None else (self.warn if cur_key == "clarity" else self.fg)
                acc_done = all(scores[k] is not None for k in ("UL", "DL", "UR", "DR"))
                acc_active = cur_key in ("UL", "DL", "UR", "DR")
                acc_col = self.accent if acc_done else (self.warn if acc_active else self.fg)

                lines.append((f"1. 主观疲劳度 ({s_min}=完全不累 ~ {s_max}=非常疲劳):  {_fmt('fatigue')}", self.f_body, f_col))
                lines.append((f"2. 动觉清晰度 ({s_min}=完全模糊 ~ {s_max}=非常清晰):  {_fmt('clarity')}", self.f_body, c_col))
                lines.append((f"3. 四方向主观准确率自评 ({s_min}=基本不准 ~ {s_max}=非常准确):", self.f_body, acc_col))
                lines.append(
                    (
                        f"左上(UL): {_fmt('UL')}   左下(DL): {_fmt('DL')}   "
                        f"右上(UR): {_fmt('UR')}   右下(DR): {_fmt('DR')}",
                        self.f_body,
                        acc_col,
                    )
                )
                lines.append(("（按数字键 1–7 依次录入 6 项评分，按 Backspace 撤销上一项）", self.f_small, self.muted))

            if ready_next:
                action_txt = "按 Space 结束实验并汇总" if is_last else f"按 Space 启动 Run {run_idx + 1}"
                lines.append((action_txt, self.f_body, self.accent))
            else:
                hint_txt = "请先完成以上 6 项评分；如需跳过剩余倒计时可按 Shift+Space"
                lines.append((hint_txt, self.f_small, self.muted))

            self._blit_center_lines(lines, y_center=self.cy - 20, line_gap=11)
            self._draw_status_badge(self.h - 100)
            pygame.display.flip()

            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    self.rec.update_run_ratings(
                        run_id,
                        scores["fatigue"] or "",
                        scores["clarity"] or "",
                        seg_qc=seg_qc,
                        dir_acc_scores=_dir_acc_dict(),
                    )
                    raise ExperimentAborted("窗口关闭")
                if ev.type == pygame.KEYDOWN:
                    if ev.key == pygame.K_ESCAPE and self._confirm_exit():
                        self.rec.update_run_ratings(
                            run_id,
                            scores["fatigue"] or "",
                            scores["clarity"] or "",
                            seg_qc=seg_qc,
                            dir_acc_scores=_dir_acc_dict(),
                        )
                        raise ExperimentAborted("Run 间按 ESC 安全退出")
                    if ev.key == pygame.K_BACKSPACE:
                        for k in reversed(score_keys):
                            if scores[k] is not None:
                                scores[k] = None
                                break
                    elif need_rating and pygame.K_1 <= ev.key <= pygame.K_9:
                        val = ev.key - pygame.K_0
                        if s_min <= val <= s_max and cur_key is not None:
                            scores[cur_key] = val
                    elif need_rating and pygame.K_KP1 <= ev.key <= pygame.K_KP9:
                        val = ev.key - pygame.K_KP0
                        if s_min <= val <= s_max and cur_key is not None:
                            scores[cur_key] = val
                    elif ev.key == pygame.K_SPACE:
                        shift_down = bool(pygame.key.get_mods() & pygame.KMOD_SHIFT)
                        if all_rated and (ready_next or shift_down):
                            self.rec.update_run_ratings(
                                run_id,
                                scores["fatigue"] if scores["fatigue"] is not None else "",
                                scores["clarity"] if scores["clarity"] is not None else "",
                                seg_qc=seg_qc,
                                dir_acc_scores=_dir_acc_dict(),
                            )
                            self.rec.save_segment(
                                f"break_after_run_{run_idx:02d}",
                                segment_type="break",
                                related_stage=f"run_{run_idx:02d}",
                                skip_if_empty=True,
                            )
                            return
            self.clock.tick(30)

    def run_all(self) -> None:
        self.wait_devices_ready()
        stages = self.params["stages"]

        if stages.get("resting_eo"):
            self.run_resting_eo()
        if stages.get("resting_ec"):
            self.run_resting_ec()
        if stages.get("eog_calib"):
            self.run_eog_calibration()
        if stages.get("practice"):
            self.run_practice()
        if stages.get("formal_runs"):
            n_runs = int(self.params["structure"]["n_runs"])
            n_trials = int(self.params["structure"]["trials_per_run"])
            mb = int(self.params["structure"]["microblock_size"])
            max_c = int(self.params["structure"]["max_consecutive_same"])
            start_run = max(1, int(self.opts.get("start_run", 1)))
            for r in range(start_run, n_runs + 1):
                run_id = f"run-{r:02d}"
                stage_name = f"run_{r:02d}"
                trials = build_trial_specs(
                    n_trials=n_trials,
                    timing=self.params["timing"],
                    triggers=self.triggers,
                    microblock_size=mb,
                    max_consecutive=max_c,
                )
                self.wait_for_space(
                    f"正式实验 Run {r} / {n_runs}（共 {n_trials} 试次）",
                    ["请受试者保持舒适坐姿、双眼轻注视屏幕中央。", "主试确认准备就绪后按 Space 开始。"],
                )
                seg_qc = self._execute_trial_block(stage_name, run_id, trials, is_practice=False)
                self.run_break_and_rating_screen(r, n_runs, run_id, seg_qc)

        self.wait_for_space(
            "全部实验流程已完成！",
            [
                "所有 EEG / fNIRS 分段原始流、事件与试次日志均已保存。",
                f"输出目录：{self.session_dir}",
            ],
            show_status=True,
        )

    def close(self) -> None:
        self.sound.close()
        try:
            pygame.quit()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="四方向运动感觉想象 EEG-fNIRS 正式同步刺激与采集软件")
    parser.add_argument("--no-gui", action="store_true", help="跳过启动弹窗，直接用命令行参数启动")
    parser.add_argument("--subject", type=str, default="sub-01", help="匿名被试编号（如 sub-01）")
    parser.add_argument("--session", type=str, default="ses-01", help="Session 编号（如 ses-01）")
    parser.add_argument("--mode", choices=["live", "mock", "demo"], default="live", help="运行模式：live / mock / demo")
    parser.add_argument("--preset", type=str, default=None, help="实验预设名（默认取 device_config.json 的 default_preset）")
    parser.add_argument("--start-run", type=int, default=1, help="起始 Run 编号（断点续采）")
    parser.add_argument("--fnirs-ip", type=str, default=None, help="手动指定 NirScan IP（默认留空自动连 5566）")
    parser.add_argument("--eeg-station", type=str, default=None, help="EEG 主机预设 key（如 desktop_2p73h8h / dell_68d7qf9 / auto）")
    parser.add_argument("--eeg-host", type=str, default=None, help="直接指定 EEG 采集主机名（覆盖 --eeg-station，如 DESKTOP-2P73H8H）")
    parser.add_argument("--display", type=int, default=0, help="刺激显示器编号（0 起）")
    parser.add_argument("--windowed", action="store_true", help="窗口化运行（便于调试）")
    parser.add_argument("--mute", action="store_true", help="关闭提示音")
    parser.add_argument("--auto-advance", action="store_true", help="自动跳过等待按 Space（供端到端自动化自测）")
    args = parser.parse_args()

    cfg = load_full_config()
    if args.no_gui:
        pkey = args.preset or cfg.get("default_preset", "standard_4s_10_12")
        stations = list(cfg.get("eeg", {}).get("stations") or [])
        s_key = args.eeg_station or str(cfg.get("eeg", {}).get("default_station") or "auto")
        matched_st = next((s for s in stations if s.get("key") == s_key), None)
        if args.eeg_host is not None:
            eeg_hostname = args.eeg_host.strip() or None
            eeg_station_key = "custom" if eeg_hostname else "auto"
            eeg_station_label = eeg_hostname or "自动匹配（任意在线 eego LSL 流）"
        elif matched_st is not None:
            eeg_hostname = matched_st.get("hostname")
            eeg_station_key = str(matched_st.get("key") or "auto")
            eeg_station_label = str(matched_st.get("label") or "EEG 主机")
        else:
            eeg_hostname = cfg.get("eeg", {}).get("hostname")
            eeg_station_key = "auto"
            eeg_station_label = str(eeg_hostname or "EEG 主机")
        launch_opts = {
            "subject_id": sanitize_subject_id(args.subject),
            "session_id": sanitize_session_id(args.session),
            "mode": args.mode,
            "eeg_station_key": eeg_station_key,
            "eeg_hostname": eeg_hostname,
            "eeg_station_label": eeg_station_label,
            "preset_key": pkey,
            "params": get_preset_params(cfg, pkey),
            "start_run": max(1, args.start_run),
            "display_index": args.display,
            "fullscreen": not args.windowed,
            "muted": args.mute,
            "fnirs_ip": args.fnirs_ip,
        }
    else:
        launch_opts = launch_config_dialog(cfg)
        if launch_opts is None:
            print("[INFO] 已取消启动。")
            return 0

    session_dir = create_session_dir(
        cfg=cfg,
        subject_id=launch_opts["subject_id"],
        session_id=launch_opts["session_id"],
        mode=launch_opts["mode"],
    )
    snapshot = {
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
        "subject_id": launch_opts["subject_id"],
        "session_id": launch_opts["session_id"],
        "mode": launch_opts["mode"],
        "eeg_station_key": launch_opts.get("eeg_station_key"),
        "eeg_hostname": launch_opts.get("eeg_hostname"),
        "eeg_station_label": launch_opts.get("eeg_station_label"),
        "preset_key": launch_opts["preset_key"],
        "start_run": launch_opts["start_run"],
        "params": launch_opts["params"],
        "triggers": cfg["triggers"],
        "visual": cfg["visual"],
        "fnirs_cfg": cfg["fnirs"],
        "eeg_cfg": cfg["eeg"],
    }
    (session_dir / "session_config_snapshot.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    recorder = DualModalSessionManager(
        cfg=cfg,
        session_dir=session_dir,
        subject_id=launch_opts["subject_id"],
        session_id=launch_opts["session_id"],
        mode=launch_opts["mode"],
        fnirs_ip=launch_opts.get("fnirs_ip"),
        eeg_hostname=launch_opts.get("eeg_hostname"),
        eeg_station_label=launch_opts.get("eeg_station_label"),
    )
    runner: StimulusRunner | None = None
    exit_code = 0
    try:
        runner = StimulusRunner(
            cfg=cfg,
            launch_opts=launch_opts,
            session_dir=session_dir,
            recorder=recorder,
            auto_advance=args.auto_advance,
        )
        runner.run_all()
        print(f"[DONE] 实验流程全部完成，数据已保存至: {session_dir}", flush=True)
    except ExperimentAborted as exc:
        print(f"[ABORT] {exc}，正在保存未落盘缓冲并安全断开设备...", flush=True)
        try:
            stage = runner.current_stage if runner is not None else "unknown"
            recorder.save_segment(f"partial_{stage}", segment_type="partial", related_stage=stage, skip_if_empty=True)
        except Exception:
            pass
        exit_code = 0
    except Exception as exc:
        print(f"[ERROR] 运行异常: {exc}", flush=True)
        exit_code = 1
    finally:
        if runner is not None:
            runner.close()
        recorder.shutdown()
        print(f"[CLEANUP] 已安全断开设备并保存日志至: {session_dir}", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
