# 自建数据集采集工作区（`self_dataset_acq/`）

本目录用于存放**自采集 EEG-fNIRS 多模态数据集**相关的实验方案、硬件与通道配置、刺激呈现与同步采集程序、链路质控脚本及脱敏台账。

## 快速入口（新 Session / 新主试必读）

- **[跨 Session 交接总览（HANDOFF.md）](HANDOFF.md)**：1 分钟了解当前联调进度、已实证真机同步指标、硬件避坑结论与下一步待办。
- **[完整操作手册与使用规范（OPERATION_MANUAL.md）](OPERATION_MANUAL.md)**：软件边界、合规红线、三机 SOP、三层参数配置、热键、Trigger 编码表、零丢弃落盘结构、下游拼接代码与故障速查。
- **[实验设计方案](protocol/四方向运动感觉想象实验设计方案_修订版.md)** · **[受试者问卷模板（脱敏）](protocol/受试者运动想象清晰度与疲劳度问卷模板.md)** · **[正式采集主程序](software/mi_acquisition_app.py)**

## 管理边界

- **不受 `exp` 管控**：本目录独立于 `experiments/runs/` 与 `EXPERIMENT_LOG.txt`，采集方案修订、刺激程序开发、设备同步联调**不需要**填写 `record.json` 或分配 `expNNN` 编号。
- **与总工作区共享 git 仓库**：直接在主仓 `main` 分支按 [GIT.md](../GIT.md) 管理；提交信息的 `scope` 统一使用 `self_dataset_acq`（例如 `docs(self_dataset_acq): ...`、`feat(self_dataset_acq): ...`）。
- **下游建模分界**：当自采数据集冻结并进入正式跨被试（LOSO）算法训练与评测时，再按常规在 `src/data/` 编写标准 `TrialSet` 适配器、在 `docs/pipelines/` 登记预处理 manifest、在 `experiments/runs/` 按 `record.json` 记录正式实验。

## 目录结构

| 子目录 | 用途 | 是否入库 |
| --- | --- | --- |
| `protocol/` | 实验设计方案、指导语、问卷模板（疲劳度/MI 清晰度）、文献与参数评审记录 | 是（文本/小图 < 5 MB） |
| `montage/` | EEG 电极与 fNIRS 光极排布图、标准/实测 3D 坐标模板、通道映射配置 | 是（< 5 MB） |
| `software/` | Python / PsychoPy 刺激呈现程序、Trigger 编码定义、LSL/TCP 接收与同步代码 | 是 |
| `qc/` | 预实验链路体检、LSL-TCP 偏移/漂移标定脚本、信号质量检查脚本与轻量汇总 | 脚本与轻量报告入库；原始试采流不入库 |
| `manifests/` | 脱敏采集进度台账（仅匿名编号如 `sub-01`）、设备偏移标定记录、数据 SHA256 清单 | 是（严禁含个人身份信息） |

## 入库与隐私红线

1. **原始与试采生理信号一律不入库**：任何实际采集的 EEG / fNIRS 原始流、导出的波形文件与压缩包统一放在主仓外的 `data/self_collected/`（或远端 `lab-h800`），严禁放入 git。
2. **被试隐私信息（PII）一律不入库**：知情同意书扫描件、真实姓名、学号、联系方式、姓名-编号对照表不得出现在本目录或仓库任何位置，仅离线加密保存。
3. **单文件 ≤ 5 MB**：受主仓 [scripts/git_guard.py](../scripts/git_guard.py) 约束；较大的视觉/视频演示素材请放 `data/self_collected/stimuli/`，此处仅保留说明或校验值。
