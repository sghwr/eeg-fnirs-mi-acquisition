# 四方向运动感觉想象 EEG-fNIRS 同步采集软件操作手册与使用规范

> **适用范围**：本手册适用于 `self_dataset_acq/` 自建数据集采集专项的所有主试人员、后续开发/维护者以及其他接手本专项的 AI Session。  
> **最后更新**：2026-12-22  
> **关联入口**：[跨 Session 交接总览](HANDOFF.md) · [自采区说明](README.md) · [实验设计方案](protocol/四方向运动感觉想象实验设计方案_修订版.md) · [问卷模板](protocol/受试者运动想象清晰度与疲劳度问卷模板.md)

---

## 一、软件边界、设计原则与合规红线（必读）

### 1.1 本软件「做什么」与「不做什么」

| 维度 | 本软件负责（In-Scope） | 本软件**不负责**（Out-of-Scope） |
| --- | --- | --- |
| **硬件采集与同步** | 自动连接 NirScan TCP `5566`（NDI V1.3.2）与选定 EEG 主机 `eego` LSL（全通道含 BIP，支持 `DESKTOP-2P73H8H / eego 1.11`、`DESKTOP-68D7QF9 / Dell eego 1.9.1` 或自动匹配）；以刺激控制机 `pylsl.local_clock()` 作为唯一主时钟并发采集、同步发标与质控告警 | 不直接控制放大器 USB 驱动（`eego_sdk`）；不自动遥控 NirScan 点击「开始采集」按钮（需人工确认排布后点击，防单槽位错乱） |
| **视觉与听觉刺激** | 按可配置时序呈现深灰低对比度窄视角刺激（十字 / 对称旋转四向箭头 / 像素级一致中心圆点 / 暗化静默缓冲点 / EOG 扫视点）及闭眼静息柔和提示音 | 不包含在线实时分类解码或神经反馈闭环（Neurofeedback） |
| **数据保存与连续性** | 全程不断链，按阶段与间隙/休息原子切分并即时落盘（`.npz` + `_qc.json`），生成 `segments_index.json`、`events.csv`、`trials.csv`、`run_ratings.csv`，确保**从双机就绪到实验结束 0 样本丢弃** | 不对原始信号做带通滤波、重参考、ICA、MBLL 浓度转换或切窗特征提取——这些属于下游离线预处理与 `src/data/` 适配器职责 |
| **流程与质控** | 提供 4 套一键预设与三层全参数调参、Run 间倒计时与 1–7 李克特主观打分、EEG 丢样本/高幅告警与 fNIRS 饱和通道告警、任意 Run 断点续采 | 不替代主试在 `eego` 侧查电极阻抗、在 NirScan 侧调光极耦合与导出 `.nirs` 冷备 |

### 1.2 六条硬性工程与科研红线

1. **严禁混用时间轴**：fNIRS 侧的 `recv_lsl_ts`（本机 TCP 到达时间，实测含 `~380 ms` 管道延迟）**严禁**替代 `fnirs_time`（NirScan 设备自身采样时间）。离线切窗与双模态对齐必须以 `fnirs_time` + 同步事件锚点（实测线性拟合残差 `std = 22.7 ms`）为准。
2. **自定义事件码必须 ≥ 10 且 ≤ 255**：NirScan「通用」模板会在采集过程中自动写入 `1–5` 号标记；配置文件 `triggers` 已内置范围校验，严禁将自定义 Trigger 改入 `1–9`。
3. **NirScan V1.2.5 必须配 NDI V1.3.2 且遵循「先连后采」**：误用 NDI V1.4.1 会每帧报 `code=3`；先点「开始采集」再连会报 `code=2`。
4. **原始生理波形与闭源 DLL 永不入 git**：所有采集数据固定落盘在主仓 `.gitignore` 忽略的 `data/self_collected/raw/`，NDI V1.3.2 DLL 固定放在 `data/self_collected/vendor/ndi_v1.3.2/DLL/`。
5. **被试隐私（PII）永不入 git**：软件已强制拦截含中文姓名的 `Subject_ID`，全流程仅使用匿名编号（如 `sub-01`、`ses-01`）。知情同意书、姓名-编号对照表仅线下加密留存。
6. **目录管理边界**：`self_dataset_acq/` 独立于主仓 `experiments/runs/` 与 `EXPERIMENT_LOG.txt`；未到数据集冻结建模阶段，不在此目录写 `record.json`，也不修改主仓 `src/`、`baselines/` 或 `handoffs/CURRENT.md`。

---

## 二、硬件拓扑与环境要求

### 2.1 三机联调架构

| 设备角色 | 硬件 / 软件版本 | 网络与接口 | 固定约定 |
| --- | --- | --- | --- |
| **刺激控制机（本机）** | Windows 64-bit，Python `3.13.5`（`pygame 2.6.1`, `pylsl 1.20.1 / liblsl 118`, `pythonnet 3.2.1`, `numpy`, `scipy`, `mne`） | 实验室路由器 Wi-Fi（**禁用有 AP 隔离的校园网 `sdu_net`**） | 唯一主时钟（`pylsl.local_clock()`）+ 刺激呈现 + 双路同步采集与落盘中心 |
| **fNIRS 采集机** | 丹阳慧创 **NirScan V1.2.5** | 同一实验室 Wi-Fi，TCP 服务端端口固定 **`5566`**（默认 `192.168.3.79`） | 本机启动即自动连 `5566`；若 DHCP 换 IP，程序自动扫描同网段 `5566` 并缓存至 `data/self_collected/last_fnirs_endpoint.json` |
| **EEG 采集机** | 可在启动弹窗下拉任选两台 EEG 主机：`DESKTOP-2P73H8H`（ANT Neuro **`eego 1.11`**）或 Dell 笔记本 `DESKTOP-68D7QF9`（ANT Neuro **`eego 1.9.1`**），亦支持「自动匹配」 | 同一实验室 Wi-Fi，原生 LSL 广播（`Enable LSL EEG streaming` 已勾选） | 进入 **`Home → Acquire`** 后自动广播 `type='EEG'`（500 Hz，自适应 66 ch 或含 24 BIP 的 90 ch） |

### 2.2 本机依赖与闭源 DLL 位置

- **NDI V1.3.2 DLL（已固化，不入 git）**：`data/self_collected/vendor/ndi_v1.3.2/DLL/`，包含 `NDILib.dll`、`HPSocketCS.dll`、`HPSocket4C_U.dll`、`HPSocket4C-SSL_U.dll`、`NDILib.dll.config`。
- 模块查找优先级：`--dll-dir` 参数 → 环境变量 `NIRSCAN_NDI_DLL_DIR` → `data/self_collected/vendor/ndi_v1.3.2/DLL` → 备用暂存路径。

---

## 三、软件目录与模块职责

```text
self_dataset_acq/
├── README.md                                  # 自采区总说明与边界
├── HANDOFF.md                                 # 跨 Session 交接总览（接手先读）
├── OPERATION_MANUAL.md                        # 本文件：完整操作手册与使用规范
├── protocol/
│   ├── 四方向运动感觉想象实验设计方案_修订版.md   # 实验设计依据
│   └── 受试者运动想象清晰度与疲劳度问卷模板.md    # 实验前/Run间/实验后（含四方向自评准确率）脱敏问卷
├── software/
│   ├── mi_acquisition_app.py                  # 【主程序】Tkinter 启动配置窗 + pygame 刺激与采集编排
│   ├── device_config.json                     # 【统一配置】5566 自动连接、4 套预设、视觉/音频/Trigger 编码表
│   ├── protocol_engine.py                     # 试次微块随机化、禁连 3 次、EOG 序列、PII 校验与路径生成
│   ├── dual_recorder.py                       # EEG+fNIRS 后台采集、零丢弃分段切片落盘与 segments_index.json
│   └── fnirs_ndi.py                           # NDI V1.3.2 共用自动连接（5566）、局域网发现与高字节 mark 解码
├── qc/
│   ├── test_fnirs_ndi.py                      # fNIRS 单路连通与打标体检脚本
│   ├── test_eeg_lsl.py                        # EEG LSL 单路扫描与丢包体检脚本
│   └── test_dual_modal_sync.py                # 双模态联合同步试采与离线 .nirs 交叉标定脚本
├── montage/                                   # 待补充：正式 EEG 64 导/BIP 通道表与 fNIRS 光极排布坐标
└── manifests/                                 # 待补充：脱敏采集台账与长时偏移标定记录
```

---

## 四、正式采集标准操作流程（SOP）

### 4.1 采前准备（每次上被试前检查）

1. **网络确认**：三台电脑连在**同一个实验室 Wi-Fi**（建议设为「专用网络」）。
2. **EEG 采集机准备（`DESKTOP-2P73H8H` 或 Dell `DESKTOP-68D7QF9`）**：
   - 连接 `EE-225` 放大器并通电，确认右下角 **`AMP` 变绿**；
   - 确认 `Options → Network Operation` 中 **`Enable LSL EEG streaming`** 已勾选；
   - 选好本次 64 导（或含 BIP）Montage，完成阻抗调试后，**保持停留在 `Home → Acquire` 实时波形界面**（此时 LSL 开始推流；若需留 `.cnt` 冷备可顺手点 Record）。
3. **NirScan fNIRS 机准备**：
   - 完成光极佩戴与光强耦合调试（尽量消除 `>= 1799` 饱和通道）；
   - 打开 `设置 → 通讯 → TCP通讯`，确认端口为 **`5566`**、按钮显示「停止」（服务在线）、**`当前连接` 为空**；
   - **关闭 `TCP通讯` 弹窗，此时先不要点「开始采集」！**
4. **实验前问卷与实体预演**：
   - 按 [问卷模板](protocol/受试者运动想象清晰度与疲劳度问卷模板.md) 完成匿名基础信息登记、4 个方向实体伸展预演与实验前简化 KVIQ-K 自评。

### 4.2 启动采集软件

在本机项目根目录打开终端运行：

```powershell
python -X utf8 self_dataset_acq/software/mi_acquisition_app.py
```

#### 启动配置弹窗（三层参数结构）
1. **第一层（每次 5 秒填完）**：
   - **被试匿名编号**：填匿名编号如 `sub-01`（程序拦截中文姓名）；**Session 编号**：如 `ses-01`。
   - **运行模式**：
     - `真机双模态采集（自动连 NirScan 5566 + EEG LSL）`：正式采人选此项；
     - `本机模拟自测`：无需真机，模拟 90 导含 BIP EEG + 11 Hz fNIRS 验收全流程；
     - `纯视觉演示模式`：不连设备，仅用于演示画面。
   - **EEG 采集主机**（下拉一键切换）：
     - `新 EEG 主机（DESKTOP-2P73H8H / eego 1.11）`（默认）；
     - `Dell 笔记本（DESKTOP-68D7QF9 / eego 1.9.1）`；
     - `自动匹配（任意在线 eego LSL 流）`。
   - **实验预设方案**（下拉一键切换）：
     - `方案标准版（正式采集：4s MI + 10-12s Rest）`：预计 `53.5 min`，内置 `2.5 s` Rest 前段静默缓冲（含在 10–12 s 内）；
     - `预实验加长版 A（5s MI + 12-15s Rest）`：预计 `60.9 min`；
     - `预实验加长版 B（6s MI + 12-15s Rest）`：预计 `63.0 min`；
     - `快速联调演示版`：约 `2.0 min` 走完全部 6 个阶段，供联调验收。
   - **流程阶段勾选与断点续采**：可自由勾选/取消 `睁眼静息`、`闭眼静息`、`EOG校准(约1分钟,可选)`、`练习试次`、`正式Run`；若中途中断重开，将「从第几个 Run 开始」改为对应编号（如 `3`）并取消前面已完成阶段即可无缝续采。
   - **刺激显示器与全屏**：接外接屏给被试时默认选中副屏全屏；单屏调试可取消勾选「全屏呈现」。
2. **第二层（点击「展开自定义实验参数」）**：
   - 支持直接修改 `Baseline / Cue / MI / Rest 静默缓冲 / Rest 随机列表 / Run 间最少休息 / 静息时长 / Run 数 / 每 Run 试次数 / 练习次数 / 微块大小 / 同向最多连出次数 / EOG 眨眼次数`；
   - 将 **Rest 静默缓冲设为 `0`** 即退回无缓冲原版；改完可点「保存为该预设默认值」或「恢复方案标准默认值」。
3. **第三层（底层 [device_config.json](software/device_config.json)）**：
   - 存放视觉配色与像素尺寸、提示音频率、fNIRS 饱和阈值、Trigger 编码表（界面隐藏防手滑误改）。

### 4.3 双机握手与正式运行（关键顺序）

1. 点 **「启动实验（自动连 5566）」** 后进入等待屏，程序会自动完成：
   - 自动连接 NirScan `5566` 端口；
   - 自动订阅选定 EEG 主机的 `eego` LSL 全通道流。
2. 当屏幕提示 **`fNIRS TCP 5566 已连上！请到 NirScan 电脑关闭弹窗并点击『开始采集』`** 时，去 NirScan 电脑点击 **「开始采集」**。
3. 屏幕底部两盏状态灯均变绿且显示 **「双模态设备已全部就绪！」** 后，主试按 **`Space`** 正式开始流程。
4. **全程不要在 NirScan 或 `eego` 上手动停止采集**，直到 5 个 Run 全部完成并看到「全部实验流程已完成！」提示后再去两边点停止（并建议在 NirScan 导出 `.nirs` 作冷备）。

### 4.4 实验热键速查（受试者全程无需任何按键）

| 按键 | 作用 |
| --- | --- |
| `Space` | 确认指导语并进入下一阶段 / 在 Run 间休息页完成打分且倒计时结束后启动下一 Run |
| `Shift + Space` | **仅限调试/特殊情况**：在 Run 间休息页已完成打分的前提下，提前跳过剩余休息倒计时 |
| `1` – `7`（或小键盘 `1`–`7`） | 在 Run 间休息页依次录入 6 项评分：「主观疲劳度」、「动觉清晰度」、以及四个方向（`左上 UL / 左下 DL / 右上 UR / 右下 DR`）主观准确率自评（`Backspace` 可逐项撤销重填） |
| `P` | 随时暂停 / 恢复实验（自动打 `80/81` 标，当前试次剩余倒计时自动顺延） |
| `ESC` | 弹出二次确认窗：按 `Y` 立即切出保存所有未落盘数据并安全释放 NirScan `5566` 槽位；按 `N`/`Space` 返回继续 |

### 4.5 命令行快捷启动（供脚本/自动化测试）

```powershell
# 无弹窗模拟全流程自测（窗口化）
python -X utf8 self_dataset_acq/software/mi_acquisition_app.py --no-gui --mode mock --preset quick_demo --windowed

# 无弹窗真机快速联调（指定从 Run 2 续采）
python -X utf8 self_dataset_acq/software/mi_acquisition_app.py --no-gui --mode live --preset quick_demo --start-run 2

# 单路链路体检（排查故障时使用）
python -X utf8 self_dataset_acq/qc/test_fnirs_ndi.py --wait-stream-sec 60
python -X utf8 self_dataset_acq/qc/test_eeg_lsl.py --scan
python -X utf8 self_dataset_acq/qc/test_dual_modal_sync.py
```

---

## 五、完整 Trigger 编码规范

> 所有事件码同步发往本机 LSL `MI_Experiment_Markers` 与 NirScan `SendMark(code)`，全部位于 **`10–99`**，避开 NirScan 通用模板自带的 `1–5`。  
> **解码提示**：在 NirScan V1.2.5 + NDI V1.3.2 实时流 `.npz` 的 `mark` 数组中，事件码存放在高字节（`raw = code << 8 = code * 256`），读取时统一使用 `fnirs_ndi.decode_ndi_mark(v)` 解码；而在 NirScan 离线导出的 `.nirs` 文件中，事件落在 `s[:, code - 1]`（1-based 列号）。

| 分类 | Trigger 码 | 含义 | 说明 |
| --- | :---: | --- | --- |
| **正式 Run 边界** | `90` / `99` | Run 开始 / Run 结束 | 与方案一致 |
| **单试次核心事件** | `10` | Trial Baseline 开始（中心十字） | 与方案一致 |
| | `11` / `12` / `13` / `14` | Cue 开始：左上 UL / 左下 DL / 右上 UR / 右下 DR | 与方案一致 |
| | `20` / `21` | MI 开始（统一圆点）/ MI 结束 | 与方案一致 |
| | `30` / `32` / `31` | Rest 开始（进入静默缓冲）/ 静默结束转为自由放松 / Rest 结束 | 若静默缓冲为 `0 s`，不发 `32`，直接由 `30` 到 `31` |
| **静息态扩展码** | `40` / `41` | 睁眼静息开始 / 结束 | 独立分段 `resting_eo` |
| | `42` / `43` | 闭眼静息开始 / 结束 | 起止配柔和提示音，独立分段 `resting_ec` |
| **练习阶段扩展码** | `50` / `51` | 练习开始 / 练习结束 | 独立分段 `practice`（不计入正式训练） |
| **EOG 校准扩展码** | `60` / `61` | EOG 校准开始 / 结束 | 可选段 `eog_calib` |
| | `62` | 自然眨眼提示 | 默认 6 次 |
| | `63` / `64` / `65` / `66` | 上 / 下 / 左 / 右 扫视目标出现 | 各 2 次 |
| | `67` / `68` / `69` / `70` | 左上 / 左下 / 右上 / 右下 对角扫视目标出现 | 各 2 次 |
| **控制扩展码** | `80` / `81` | 主试按 `P` 暂停 / 恢复 | 仅在触发暂停时出现 |

---

## 六、落盘文件结构与下游无缝拼接规范

### 6.1 单次采集目录结构（位于 git 忽略目录）

```text
data/self_collected/raw/<sub-XX>/<ses-XX>/<YYYYMMDD-HHMMSS>_<mode>/
├── session_config_snapshot.json   # 本次运行的完整参数、预设、视觉与 Trigger 不可变快照
├── eeg_channels.json              # EEG LSL 全通道元数据（含 ref / bip / trigger / counter 列索引）
├── segments_index.json            # 【核心索引】按顺序登记全部正式段+间隙/休息段及跨段连续性核验
├── events.csv                     # 逐事件流水日志（双主时钟戳、NDI 发送耗时、最新设备时间）
├── trials.csv                     # 逐试次主表（含方案全部字段 + 静默缓冲时长 + 回填的评分）
├── run_ratings.csv                # 每 Run 质控汇总与主观疲劳度/动觉清晰度表
└── segments/
    ├── 001_gap_before_resting_eo_{eeg.npz, fnirs.npz, qc.json}
    ├── 002_resting_eo_{eeg.npz, fnirs.npz, qc.json}
    ├── ...
    ├── 010_run_01_{eeg.npz, fnirs.npz, qc.json}
    ├── 011_break_after_run_01_{eeg.npz, fnirs.npz, qc.json}
    └── 015_gap_tail_after_session_{eeg.npz, fnirs.npz, qc.json}
```

### 6.2 `trials.csv` 字段说明

完整覆盖方案字段并补充静默缓冲字段：
`Subject_ID, Session_ID, Run_ID, Trial_ID, MI_Class, PsychoPy_Time, Cue_Onset, MI_Onset, MI_Offset, Rest_Onset, Rest_Active_Onset, Rest_Offset, ITI_Duration, Quiet_Buffer_Duration, LSL_Marker_Timestamp, fNIRS_Device_Timestamp, TCP_Receive_Timestamp, Fatigue_Score, MI_Clarity_Score`。

### 6.3 下游如何拼接为整场无缝连续流（零丢弃验证）

`segments_index.json` 的 `continuity_summary.eeg_counter_continuous` 为 `true` 且 `total_eeg_counter_drops == 0` 表示整场 0 丢样本。下游脚本只需按 `segments` 列表顺序拼接即可恢复整场连续 EEG / fNIRS：

```python
import json, numpy as np
from pathlib import Path

session_dir = Path("data/self_collected/raw/sub-01/ses-01/<timestamp>_live")
idx = json.loads((session_dir / "segments_index.json").read_text(encoding="utf-8"))

# 1) 拼接整场无缝 EEG（含正式段 + 间隙/休息段）
eeg_data = np.vstack([np.load(session_dir / s["eeg_file"])["data"] for s in idx["segments"] if s["eeg_file"]])
eeg_ts_local = np.concatenate([np.load(session_dir / s["eeg_file"])["ts_local"] for s in idx["segments"] if s["eeg_file"]])

# 2) 拼接整场无缝 fNIRS（严格以 fnirs_time 作时间轴）
fnirs_intensity = np.vstack([np.load(session_dir / s["fnirs_file"])["frame_data"] for s in idx["segments"] if s["fnirs_file"]])
fnirs_time = np.concatenate([np.load(session_dir / s["fnirs_file"])["fnirs_time"] for s in idx["segments"] if s["fnirs_file"]])
fnirs_mark_raw = np.concatenate([np.load(session_dir / s["fnirs_file"])["mark"] for s in idx["segments"] if s["fnirs_file"]])
```

> 若只需单独加载某一个正式 Run（如 `run_01`），在 `idx["segments"]` 中按 `s["segment_type"] == "formal"` 和 `s["stage"] == "run_01"` 定位对应文件即可，无需手动裁切。

---

## 七、常见故障速查（Troubleshooting）

| 现象 | 根因 | 解决步骤 |
| --- | --- | --- |
| 启动提示「未能自动连接到 NirScan TCP 5566」 | 两机不在同一局域网、NirScan 服务未开、或 `当前连接` 被旧进程占住 | 核对两机同连实验室 Wi-Fi；在 NirScan `TCP通讯` 点「停止」再点「启动」清空旧槽位；关闭弹窗后重开本程序 |
| 提示「检测到 ... 处于 idle」 | EEG 采集机 `eego` 停在 Welcome 页或放大器未进入采集预览 | 在对应 EEG 采集机的 `eego` 确认右下角 `AMP` 为绿，点击左上角 **`Home → Acquire`**，本机自动继续 |
| fNIRS 报 `OnDataError code=2: Data Received before SD` | 在本程序连上 `5566` 之前就已经点了 NirScan「开始采集」 | 先在 NirScan 点「停止采集」，启动本程序连上 `5566` 后，再在 NirScan 点「开始采集」 |
| fNIRS 报 `OnDataError code=3: Frame Length and SD mismatch` | 误加载了 NDI V1.4.1 DLL | 检查环境变量 `NIRSCAN_NDI_DLL_DIR` 未指向 V1.4.1，确保优先使用 `data/self_collected/vendor/ndi_v1.3.2/DLL` |
| Run 间状态灯显示 `fNIRS 饱和(>=1799)列` 偏多 | 光极漏光或受试者皮肤过薄/增益偏高 | 趁 Run 间休息微调对应光极压紧度与遮光帽（不关闭采集流），并在问卷备注栏登记 |
| 实验中途崩溃或被试临时要求中断 | 意外断网/误触退出 | 已完成的全部阶段和间隙段都已即时落盘；重新启动软件，在弹窗中仅勾选剩余阶段并将「从第几个 Run 开始」设为下一未完成 Run 即可续采 |
