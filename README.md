# video-remake Skill（TikTok 爆款短视频拆解与 1:1 复刻）

专为 TikTok 内容团队打造的爆款带货/演示短视频拆解与 1:1 复刻技能，支持 **Codex（Windows）** 与 **Antigravity（反重力）**，直接生成适配 **Google Flow（Omni 1.2）** 与 **即梦 / 火山方舟 Seedance（2.0 / 2.5）** 的无损参考图、双语提示词与拆解分析报告。

## 一、Windows 员工一键安装（免装 Git）

### 方式 1：直接发给 Codex（最省心，复制粘贴即可）

打开电脑上的 **Codex**（新建对话），把下面这句话整段复制发送：

```text
请帮我运行以下 PowerShell 命令，把团队最新的 video-remake 技能安装（或更新）到我本机 Codex 目录并配齐依赖，完成后告诉我安装的版本和路径：
irm https://raw.githubusercontent.com/VANTEAN1027/video-remake-skill/main/install.ps1 | iex
```

### 方式 2：在 Windows PowerShell 里直接运行

```powershell
irm https://raw.githubusercontent.com/VANTEAN1027/video-remake-skill/main/install.ps1 | iex
```

> 脚本会一次性自动配齐完整本地环境（`av`、`Pillow`、`imageio-ffmpeg` 及本地英文/外语口播精确听写 `faster-whisper`），全员统一标准、离线免费且更省额度。

安装完成后，**重开一个新对话**：
- 在 **Codex** 中输入 `$video-remake` 即可调用；
- 如果本机装有 **Antigravity（反重力）**，脚本会自动以实体目录同步，重开对话输入 `/video-remake` 即可调用。

---

## 二、后续一键同步更新

当团队优化升级了技能版本，员工只需**再执行一次上面的同一句话或同一行命令**即可自动覆盖升级到最新版（不会影响已导出的视频项目文件）。

---

## 三、标准导出目录说明

每复刻一条新视频（建议重开一个新对话），工程文件默认保存在**当前项目文件夹**中，按 `MMDD-复刻<产品名>-NN` 自动顺延编号（例如 `1216-复刻彩带-01`、`1216-复刻彩带-02`）：

```text
当前项目文件夹/
└── 1216-复刻彩带-01/
    ├── 拆解分析报告.md       # 视频类型、核心表达、爆点、口播 1:1 中英对照、原片字幕清单
    ├── 交付/                # 纯净投产包（A/、B/ 无损参考图 + UTF-8 提示词.txt）
    └── _work/               # AI 中间工作台与返工底稿（成片验收后可随时删除）
```

## 四、每周团队复刻用量一键脱敏导出（默认近 6 天）

员工每周五（大周）或周六（小周）在复刻项目文件夹的 Codex 对话框发送下方口令（或直接在 PowerShell 运行同一命令，消耗 0 Token），即可在当前目录生成轻量脱敏周报 `周报_<员工名>_YYYYMMDD.zip`（含 `00_本周复刻用量汇总表.csv`、`01_工程目录核查表.csv` 与 `02_周报摘要.md`，自动跳过视频与图片二进制）：

```powershell
$ch = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { "$env:USERPROFILE\.codex" }; python "$ch\skills\video-remake\scripts\export_weekly_audit.py" --days 6 --name "你的名字"
```

## 五、仓库结构

- `skills/video-remake/`：完整 Skill 文件（`SKILL.md`、`references/`、`scripts/probe_video.py`、`scripts/build_pack.py`、`scripts/export_weekly_audit.py`、`assets/`、`agents/`）
- `install.ps1`：Windows 一键安装 / 更新脚本（自动检测 `CODEX_HOME` 与反重力目录，默认一步配齐 `av`、`Pillow`、`imageio-ffmpeg` 与 `faster-whisper`）
- `VERSION` / `CHANGELOG.md`：版本号与更新日志
