# 四方向运动感觉想象同步 EEG-fNIRS 采集软件

本仓库是从研究工作区导出的**独立部署版**采集软件，包含视觉刺激呈现、ANT Neuro `eego 1.9.1`（LSL 全通道含 BIP）+ 丹阳慧创 `NirScan V1.2.5`（NDI V1.3.2，自动连 `5566`）双模态同步采集、零丢弃分段切片落盘、链路质控脚本、实验方案与脱敏问卷模板。

## 文档入口

- **[完整操作手册与使用规范](self_dataset_acq/OPERATION_MANUAL.md)**：三机 SOP、三层参数配置、热键、Trigger 编码表、零丢弃落盘与无缝拼接代码、故障排查。
- **[跨 Session 交接总览](self_dataset_acq/HANDOFF.md)**：真机标定结果、核心硬件避坑点与待办。
- **[实验设计方案](self_dataset_acq/protocol/四方向运动感觉想象实验设计方案_修订版.md)** · **[受试者脱敏问卷模板](self_dataset_acq/protocol/受试者运动想象清晰度与疲劳度问卷模板.md)**。

## 新电脑快速部署（Windows 10/11，64 位）

1. **安装基础环境**：安装 **64 位 Python 3.11–3.13**（python.org 官方安装包，勾选 `Add python.exe to PATH` 与默认 `tcl/tk`）和 **Git**。
2. **拉取本仓库**并初始化虚拟环境：
   ```powershell
   git clone https://github.com/sghwr/eeg-fnirs-mi-acquisition.git
   cd eeg-fnirs-mi-acquisition
   .\setup_env.bat
   ```
3. **拷入慧创闭源 NDI V1.3.2 DLL（共 5 个文件，不入 git）**：
   将以下 5 个文件复制到本目录的 `data\self_collected\vendor\ndi_v1.3.2\DLL\` 下：
   - `NDILib.dll`
   - `NDILib.dll.config`
   - `HPSocketCS.dll`
   - `HPSocket4C_U.dll`
   - `HPSocket4C-SSL_U.dll`
4. **离线体检与启动**：
   ```powershell
   # 1) 验证 NDI V1.3.2 DLL 加载正常
   .\.venv\Scripts\python.exe -X utf8 self_dataset_acq/qc/test_fnirs_ndi.py --dry-run

   # 2) 启动图形化采集主程序（也可直接双击 start_acquisition.bat）
   .\.venv\Scripts\python.exe -X utf8 self_dataset_acq/software/mi_acquisition_app.py
   ```
5. **数据安全提醒**：所有采集的原始波形、日志与索引均自动保存至被 `.gitignore` 忽略的 `data/self_collected/raw/<sub-XX>/<ses-XX>/`，严禁将原始生理数据、被试隐私（PII）或闭源 DLL 提交到 Git。
