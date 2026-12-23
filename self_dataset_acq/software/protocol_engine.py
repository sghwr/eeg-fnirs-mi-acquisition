#!/usr/bin/env python3
"""四方向运动感觉想象（MI）实验协议引擎：配置读写、试次微块随机化、EOG 序列与输出目录管理。"""

from __future__ import annotations

import copy
import datetime as dt
import json
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


SOFTWARE_DIR = Path(__file__).resolve().parent
REPO_ROOT = SOFTWARE_DIR.parents[1]
CONFIG_PATH = SOFTWARE_DIR / "device_config.json"

DIRECTIONS = ("UL", "DL", "UR", "DR")
DIRECTION_LABELS_ZH = {
    "UL": "左上",
    "DL": "左下",
    "UR": "右上",
    "DR": "右下",
}
DIRECTION_TRIGGER_KEYS = {
    "UL": "cue_UL",
    "DL": "cue_DL",
    "UR": "cue_UR",
    "DR": "cue_DR",
}


@dataclass(frozen=True)
class TrialSpec:
    trial_id: int
    mi_class: str
    cue_trigger: int
    baseline_s: float
    cue_s: float
    mi_s: float
    iti_s: float
    quiet_buffer_s: float
    rest_active_s: float


@dataclass(frozen=True)
class EogStepSpec:
    step_id: int
    action: str          # blink / up / down / left / right / ul / dl / ur / dr
    label_zh: str
    trigger_code: int
    hold_s: float
    return_s: float


def load_full_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or CONFIG_PATH
    if not path.is_file():
        raise FileNotFoundError(f"未找到实验配置文件: {path}")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    validate_triggers(cfg.get("triggers", {}))
    return cfg


def save_full_config(cfg: dict[str, Any], config_path: Path | None = None) -> None:
    validate_triggers(cfg.get("triggers", {}))
    path = config_path or CONFIG_PATH
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def validate_triggers(triggers: dict[str, int]) -> None:
    """确保所有自定义 Trigger 均在 10..255 且无重复（避开 NirScan 通用模板 1..5）。"""
    seen: dict[int, str] = {}
    for k, v in triggers.items():
        iv = int(v)
        if not (10 <= iv <= 255):
            raise ValueError(f"Trigger {k}={iv} 超出安全范围 [10, 255]（1–5 与 NirScan 模板冲突）")
        if iv in seen:
            raise ValueError(f"Trigger 编码冲突：{k} 与 {seen[iv]} 均为 {iv}")
        seen[iv] = k


def get_preset_params(cfg: dict[str, Any], preset_key: str) -> dict[str, Any]:
    presets = cfg.get("presets", {})
    if preset_key not in presets:
        raise KeyError(f"未知实验预设: {preset_key}（可选: {list(presets.keys())}）")
    return copy.deepcopy(presets[preset_key])


def sanitize_subject_id(raw: str) -> str:
    """校验匿名被试编号，阻止明显中文姓名或非法路径字符。"""
    s = raw.strip()
    if not s:
        raise ValueError("被试编号不能为空（建议使用匿名编号，例如 sub-01）。")
    if re.search(r"[\u4e00-\u9fff]", s):
        raise ValueError("为保护被试隐私，被试编号禁止使用中文姓名，请改用匿名编号（例如 sub-01）。")
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", s):
        raise ValueError("被试编号仅允许字母、数字、连字符和下划线（长度 2–32，例如 sub-01）。")
    return s


def sanitize_session_id(raw: str) -> str:
    s = raw.strip()
    if not s:
        return "ses-01"
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", s):
        raise ValueError("Session 编号仅允许字母、数字、连字符和下划线（例如 ses-01）。")
    return s


def parse_float_list(text: str) -> list[float]:
    vals: list[float] = []
    for part in re.split(r"[,，\s]+", text.strip()):
        if not part:
            continue
        v = float(part)
        if v <= 0:
            raise ValueError(f"时长必须为正数，收到: {v}")
        vals.append(v)
    if not vals:
        raise ValueError("随机休息时长列表不能为空（例如 10,11,12）。")
    return vals


def _has_forbidden_run(seq: list[str], max_consecutive: int) -> bool:
    if max_consecutive <= 0:
        return False
    run_len = 1
    for i in range(1, len(seq)):
        if seq[i] == seq[i - 1]:
            run_len += 1
            if run_len > max_consecutive:
                return True
        else:
            run_len = 1
    return False


def generate_balanced_directions(
    n_trials: int,
    microblock_size: int = 8,
    max_consecutive: int = 2,
    rng: random.Random | None = None,
) -> list[str]:
    """按微块均衡生成四方向试次序列，并严格约束不连续出现超过 max_consecutive 次同向。"""
    if n_trials <= 0 or n_trials % 4 != 0:
        raise ValueError(f"每 Run/练习试次数必须为 4 的正整数倍，收到: {n_trials}")
    rng = rng or random.Random()

    # 计算合理的微块划分（每个微块均为 4 的倍数）
    mb = max(4, (microblock_size // 4) * 4)
    block_sizes: list[int] = []
    rem = n_trials
    while rem > 0:
        sz = min(mb, rem)
        if sz % 4 != 0:
            sz = (sz // 4) * 4
        if sz == 0:
            sz = rem
        block_sizes.append(sz)
        rem -= sz

    for _outer in range(500):
        seq: list[str] = []
        ok_all = True
        for bsz in block_sizes:
            per_cls = bsz // 4
            pool = list(DIRECTIONS) * per_cls
            placed = False
            for _inner in range(300):
                rng.shuffle(pool)
                cand = seq + pool
                if not _has_forbidden_run(cand, max_consecutive):
                    seq = cand
                    placed = True
                    break
            if not placed:
                ok_all = False
                break
        if ok_all and len(seq) == n_trials and not _has_forbidden_run(seq, max_consecutive):
            return seq

    # 极端兜底：直接整段回溯构造
    counts = {d: n_trials // 4 for d in DIRECTIONS}
    seq = []
    for _ in range(n_trials):
        cands = [d for d in DIRECTIONS if counts[d] > 0]
        rng.shuffle(cands)
        cands.sort(key=lambda d: counts[d], reverse=True)
        chosen = None
        for d in cands:
            if not _has_forbidden_run(seq + [d], max_consecutive):
                chosen = d
                break
        if chosen is None:
            chosen = cands[0]
        seq.append(chosen)
        counts[chosen] -= 1
    return seq


def generate_balanced_itis(
    n_trials: int,
    iti_choices_s: list[float],
    rng: random.Random | None = None,
) -> list[float]:
    """从离散 Rest/ITI 列表中按等概率随机抽取，尽量保持每 Run 内各档时长均衡。"""
    rng = rng or random.Random()
    choices = [float(x) for x in iti_choices_s]
    k = len(choices)
    if k == 1:
        return [choices[0]] * n_trials
    base = choices * (n_trials // k)
    rem = rng.sample(choices, n_trials % k)
    out = base + rem
    rng.shuffle(out)
    return out


def build_trial_specs(
    n_trials: int,
    timing: dict[str, Any],
    triggers: dict[str, int],
    microblock_size: int = 8,
    max_consecutive: int = 2,
    seed: int | None = None,
) -> list[TrialSpec]:
    """构建单个练习段或正式 Run 的全部试次计划。"""
    rng = random.Random(seed)
    dirs = generate_balanced_directions(
        n_trials=n_trials,
        microblock_size=microblock_size,
        max_consecutive=max_consecutive,
        rng=rng,
    )
    itis = generate_balanced_itis(n_trials, timing["rest_iti_choices_s"], rng=rng)
    baseline_s = float(timing["baseline_s"])
    cue_s = float(timing["cue_s"])
    mi_s = float(timing["mi_s"])
    req_quiet = max(0.0, float(timing.get("rest_quiet_buffer_s", 0.0)))

    specs: list[TrialSpec] = []
    for idx, (d, iti) in enumerate(zip(dirs, itis), start=1):
        # 静默缓冲包含在总 Rest/ITI 内部（不拉长总试次时长）
        q_s = min(req_quiet, iti)
        active_s = max(0.0, round(iti - q_s, 4))
        specs.append(
            TrialSpec(
                trial_id=idx,
                mi_class=d,
                cue_trigger=int(triggers[DIRECTION_TRIGGER_KEYS[d]]),
                baseline_s=baseline_s,
                cue_s=cue_s,
                mi_s=mi_s,
                iti_s=iti,
                quiet_buffer_s=q_s,
                rest_active_s=active_s,
            )
        )
    return specs


def build_eog_sequence(eog_cfg: dict[str, Any], triggers: dict[str, int]) -> list[EogStepSpec]:
    """构建可选的 ~1 分钟 EOG 校准段（眨眼 + 上/下/左/右 + 四对角扫视，全部独立 Trigger）。"""
    steps: list[EogStepSpec] = []
    step_id = 0

    blink_count = int(eog_cfg.get("blink_count", 6))
    blink_cue_s = float(eog_cfg.get("blink_cue_s", 1.2))
    blink_isi_s = float(eog_cfg.get("blink_isi_s", 1.3))
    for _ in range(blink_count):
        step_id += 1
        steps.append(
            EogStepSpec(
                step_id=step_id,
                action="blink",
                label_zh="自然眨眼一次",
                trigger_code=int(triggers["eog_blink"]),
                hold_s=blink_cue_s,
                return_s=blink_isi_s,
            )
        )

    hold_s = float(eog_cfg.get("saccade_hold_s", 1.2))
    ret_s = float(eog_cfg.get("saccade_return_s", 1.3))

    cardinal = [
        ("up", "看向上方目标点", "eog_up"),
        ("down", "看向下方目标点", "eog_down"),
        ("left", "看向左侧目标点", "eog_left"),
        ("right", "看向右侧目标点", "eog_right"),
    ]
    for _ in range(int(eog_cfg.get("cardinal_repeats", 2))):
        for act, zh, tkey in cardinal:
            step_id += 1
            steps.append(
                EogStepSpec(
                    step_id=step_id,
                    action=act,
                    label_zh=zh,
                    trigger_code=int(triggers[tkey]),
                    hold_s=hold_s,
                    return_s=ret_s,
                )
            )

    diagonal = [
        ("ul", "看向左上角目标点", "eog_ul"),
        ("dl", "看向左下角目标点", "eog_dl"),
        ("ur", "看向右上角目标点", "eog_ur"),
        ("dr", "看向右下角目标点", "eog_dr"),
    ]
    for _ in range(int(eog_cfg.get("diagonal_repeats", 2))):
        for act, zh, tkey in diagonal:
            step_id += 1
            steps.append(
                EogStepSpec(
                    step_id=step_id,
                    action=act,
                    label_zh=zh,
                    trigger_code=int(triggers[tkey]),
                    hold_s=hold_s,
                    return_s=ret_s,
                )
            )
    return steps


def estimate_session_minutes(params: dict[str, Any], start_run: int = 1) -> float:
    """估算当前参数配置下的总实验时长（分钟），供启动页展示给主试参考。"""
    stages = params["stages"]
    timing = params["timing"]
    struct = params["structure"]
    eog_cfg = params["eog"]
    total_s = 0.0
    if stages.get("resting_eo"):
        total_s += float(timing["resting_eo_s"])
    if stages.get("resting_ec"):
        total_s += float(timing["resting_ec_s"])
    if stages.get("eog_calib"):
        total_s += int(eog_cfg["blink_count"]) * (float(eog_cfg["blink_cue_s"]) + float(eog_cfg["blink_isi_s"]))
        n_sac = 4 * (int(eog_cfg["cardinal_repeats"]) + int(eog_cfg["diagonal_repeats"]))
        total_s += n_sac * (float(eog_cfg["saccade_hold_s"]) + float(eog_cfg["saccade_return_s"]))
    avg_iti = sum(float(x) for x in timing["rest_iti_choices_s"]) / max(1, len(timing["rest_iti_choices_s"]))
    trial_s = float(timing["baseline_s"]) + float(timing["cue_s"]) + float(timing["mi_s"]) + avg_iti
    if stages.get("practice"):
        total_s += int(struct["practice_trials"]) * trial_s
    if stages.get("formal_runs"):
        n_runs = max(0, int(struct["n_runs"]) - max(1, start_run) + 1)
        total_s += n_runs * int(struct["trials_per_run"]) * trial_s
        if n_runs > 1:
            total_s += (n_runs - 1) * float(timing["min_run_break_s"])
    return round(total_s / 60.0, 1)


def create_session_dir(
    cfg: dict[str, Any],
    subject_id: str,
    session_id: str,
    mode: str,
    out_root_override: Path | None = None,
) -> Path:
    """在 git 忽略目录 data/self_collected/raw/<sub-XX>/<ses-XX>/ 下创建本次采集目录。"""
    raw_root = out_root_override or (REPO_ROOT / cfg.get("storage", {}).get("raw_root_rel", "data/self_collected/raw"))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    session_dir = raw_root / subject_id / session_id / f"{stamp}_{mode}"
    (session_dir / "segments").mkdir(parents=True, exist_ok=True)
    return session_dir
