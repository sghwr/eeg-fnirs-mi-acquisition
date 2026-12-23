# 自建数据集采集专项交接总览（`self_dataset_acq/`）

> **最后更新**：2026-12-23（北京时间）  
> **阅读顺序**：新接手本专项的同学或 AI Session，请先读本页了解**当前状态、已实证结论与下一步**；需要上机操作、排查故障或查阅 Trigger/落盘细节时，请直接查阅 **[完整操作手册与使用规范（OPERATION_MANUAL.md）](OPERATION_MANUAL.md)**。

---

## 1. 当前完成状态一览（2026-12-22）

| 模块 | 状态 | 关键证据与文件 |
| --- | --- | --- |
| **fNIRS 无线链路**（慧创 NirScan V1.2.5） | **已实机全打通** | `NDI V1.3.2` 自动连固定端口 **`5566`**（[fnirs_ndi.py](software/fnirs_ndi.py)）；DLL 已固化至 git 忽略目录 `data/self_collected/vendor/ndi_v1.3.2/DLL/`；实测 11 Hz 实时光强 + 20 Hz 离线 `.nirs` 落盘均零报错、零丢帧 |
| **EEG 无线链路**（ANT Neuro `eego 1.9.1` + `EE-225`） | **已实机全打通** | Dell 进入 `Acquire` 后原生零配置 LSL 推流（`EE225-000000-000484`），自适应全通道含 BIP；实测 `500.000 Hz`、硬件 `counter` 丢样本 = **`0`**、`time_correction` 精度 `< 0.3 ms` |
| **双模态联合同步标定** | **已实机 60 s 验证通过** | 见下方第 2 节实机标定数据（`20261222-165606_dual_sync`）；同步质控脚本：[test_dual_modal_sync.py](qc/test_dual_modal_sync.py) |
| **正式刺激与同步采集软件** | **v1.0 已完成并通过全链路 E2E 自测** | 主程序 [mi_acquisition_app.py](software/mi_acquisition_app.py)、配置 [device_config.json](software/device_config.json)、协议引擎 [protocol_engine.py](software/protocol_engine.py)、零丢弃双模态引擎 [dual_recorder.py](software/dual_recorder.py)；已通过 200 次随机化校验、视觉像素对称性校验、15 段全程零丢弃（90 ch 含 24 BIP EEG + 11 Hz fNIRS）E2E 自测 |
| **实验方案与脱敏问卷** | **已齐备** | [四方向运动感觉想象实验设计方案_修订版.md](protocol/四方向运动感觉想象实验设计方案_修订版.md) · [受试者运动想象清晰度与疲劳度问卷模板.md](protocol/受试者运动想象清晰度与疲劳度问卷模板.md)（含实验后四方向主观准确率自评） |
| **真机全流程联跑 & 通道排布建档** | **待执行（下一步）** | 见第 4 节待办清单 |

---

## 2. 已实证的真机关键指标与核心避坑结论（勿重复踩坑）

### 2.1 2026-12-22 首次真机 60 s 双模态联合同步标定（`20261222-165606_dual_sync`）
- **EEG（`EE225-000000-000484` via LSL）**：`30,030 × 66`（`60.059 s`），有效采样率严格 **`500.000 Hz`**（`dt = 2.0 ms [2.0, 2.0]`），硬件 `counter` (`363861..393890`) 丢样本 **`0`**；`time_correction = +19722.7197 s`（`std = 0.287 ms`，漂移 `+0.58 ms/min`）；12/12 事件匹配最大误差 **`0.917 ms`**。
- **fNIRS（NirScan V1.2.5 via NDI V1.3.2 自动直连 `192.168.3.79:5566`）**：`662 × 54`（`10 src × 8 det`，`730/808/850 nm`，设备时长 `60.091 s`），有效采样率严格 **`11.000 Hz`**（`dt = 90.909 ms`），`OnDataError = 0`；高字节解码后 **12/12 事件实时回显全部命中**。
- **对齐精度与管道延迟**：双路重叠 **`60.007 s`**；以 `fnirs_time` 对齐主时钟 `t_lsl_mid`，12 点线性拟合残差 **`std = 22.70 ms, max = 39.67 ms`**（严格小于 11 Hz 半帧量化极限 `45.45 ms`）；主机端实时回显 RTT 中位 **`380.7 ms`**（`266.8–457.3 ms`），证实离线对齐必须用 `fnirs_time` 而非 `recv_lsl_ts`。
- **离线 `.nirs` 落盘验证（2026-12-21）**：20 Hz 排布下无线发送 `10, 11, 12, 13, 14, 99`（间隔 `1.0 s`），`.nirs` `s` 矩阵全部命中于帧 `1625..1725`（严格 20 帧 = `1.000 s` 间距，零抖动）。

### 2.2 四条必须牢记的硬件坑
1. **NDI SDK 版本**：NirScan V1.2.5 必须用 **`NDI V1.3.2`**（类名 `NDILib.TcpDataClient`）；用 `V1.4.1` 会每帧报 `code=3: Frame Length and SD mismatch`。
2. **单槽位先连后采**：NirScan TCP `5566` 仅支持单客户端槽位且只在点「开始采集」瞬间发送 `SD 帧`；必须**先启动本机程序连上 `5566`**，再关掉 NirScan 的 `TCP通讯` 弹窗点「开始采集」。
3. **高字节 `mark` 与模板冲突**：实时帧 `mark` 为高字节编码（`code << 8 = code * 256`），已内置 `decode_ndi_mark()` 自动解码；NirScan「通用」模板会自动写入 `1–5` 号标记，所有自定义码一律固定在 **`10–99`**。
4. **`eego 1.9.1` 推流机制**：仅在接好 `EE-225` 且进入 **`Home → Acquire`** 后对外广播 `type='EEG'` LSL 流（未进 Acquire 时广播 `type='idle'`）；且 `eego` 不自动订阅外部 LSL `Markers` 流，故架构已定为**本机主时钟统一拉取 EEG + fNIRS + 记录事件**（Dell 可同步点 Record 留 `.cnt` 冷备）。

---

## 3. 软件已内置的关键设计（v1.0）

- **双 EEG 主机可选（2026-12-23 增量更新）**：启动弹窗与命令行（`--eeg-station` / `--eeg-host`）均支持在 `DESKTOP-2P73H8H`（`eego 1.11`）、`DESKTOP-68D7QF9`（Dell `eego 1.9.1`）与「自动匹配」间一键切换；按 LSL `hostname` 过滤匹配并在检测到其他主机或 `idle` 状态时给出明确提示。
- **开机自动连 `5566`**：固定默认端口 `5566`，优先直连「上次成功 IP → 默认 `192.168.3.79`」，换 IP 时自动扫描当前局域网 `/24` 的 `5566` 并缓存至 `data/self_collected/last_fnirs_endpoint.json`。
- **全参数配置化 + 4 套预设**：`方案标准版（4s+10-12s）`、`预实验加长版 A（5s+12-15s）`、`预实验加长版 B（6s+12-15s）`、`快速联调演示版（~2 min）`；启动弹窗分两层，支持直接调参并保存。
- **三项防御设计**：
  1. Rest 前段静默缓冲（默认 `2.5 s`，含在总 Rest 内，参数设 `0` 即原版，保护 EEG PMBR 与 fNIRS 达峰）；
  2. 可选 1 分钟 EOG 校准段（位于静息态后、练习前，独立 Trigger `60–70`，可一键取消勾选跳过）；
  3. EEG LSL 自适应全通道（含 BIP，如 66 ch / 90 ch 均完整保存并写入 `eeg_channels.json`）。
- **全程 0 样本丢弃分段落盘**：正式段（`resting_eo` / `resting_ec` / `eog_calib` / `practice` / `run_01..05`）与所有间隙/休息/尾段（`gap_before_*` / `break_after_run_*` / `gap_tail_after_session`）均按 3 位全局序号独立切出落盘并登记于 `segments_index.json`；按索引拼接即为无缝连续整场原始流（模拟 E2E 实测 15 段拼接 `19,500` EEG 样本、`636` fNIRS 帧，总丢样本 = `0`）。

---

## 4. 下一步待办清单（接手直接从这里继续）

1. **【P0】真机运行一次「快速联调演示版」（约 2 分钟）**：
   - 运行 `python -X utf8 self_dataset_acq/software/mi_acquisition_app.py`，选 `真机双模态采集` + `快速联调演示版`，验证真实双机下的 `segments_index.json`（确认 `eeg_counter_continuous == true`、`total_eeg_counter_drops == 0`、`fNIRS` 所有高字节 mark 回显一致），并可选用 NirScan 导出的 `.nirs` 交叉核验一次。
2. **【P1】固化正式电极/光极排布到 `montage/`**：
   - 确认正式采人时 Dell `eego` 所选 64 导/BIP Montage 模板名称（如 `EEG64-CA-208` 或 `EEG64-BIP24-*`）与实际通道名称顺序，以及 NirScan 正式光极排布和 3D/2D 坐标，登记进 `self_dataset_acq/montage/`。
3. **【P1】补建脱敏采集台账模板到 `manifests/`**：
   - 建立 `manifests/subjects_manifest.csv`（仅匿名 `sub-XX`、`ses-XX`、预设版本、质量结论、原始数据 SHA256，严禁任何 PII）及预实验调参对比记录（如 `4s+10-12s` vs `5-6s+12-15s`）。
4. **【P2】预实验 1–2 名被试后决定是否固化正式参数，并在合适时机按 `scope=self_dataset_acq` 提交代码**（提交前必过 `python -X utf8 scripts/git_guard.py audit`）。

---

## 5. 其他 Session 接手约束提醒

- **不要改动主仓算法线交接**：主仓 `handoffs/CURRENT.md` 属于离线/在线模型训练线（`exp114` 等），本自采专项交接统一只更新本文件 `self_dataset_acq/HANDOFF.md` 与 `self_dataset_acq/OPERATION_MANUAL.md`。
- **验收与合规自查命令**：
  ```powershell
  # 1) 启动采集软件（或无弹窗模拟自测）
  python -X utf8 self_dataset_acq/software/mi_acquisition_app.py
  python -X utf8 self_dataset_acq/software/mi_acquisition_app.py --no-gui --mode mock --preset quick_demo --auto-advance --windowed

  # 2) 提交前合规审计（确保无原始数据、无 DLL、无 PII 进入 git）
  python -X utf8 scripts/git_guard.py audit
  ```
