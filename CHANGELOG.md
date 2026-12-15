# 更新日志

## v1.0.0 (2026-12-16)
- 首次公开团队生产版 `video-remake` Skill（兼容 Codex 与 Antigravity）
- 核心能力：
  - `probe_video.py prep --product` 一键建工程目录（`MMDD-复刻<产品名>-NN` 自动顺延编号）+ 元数据/硬切/总览图/可选本地 ASR 一步出齐
  - 强制每段 >=6 张真实时间轴关键帧锚点，默认保护原片无损产品像素区，局部换人换景采用两波并发 + 单图最多返工 1 次熔断
  - 按官方原生 `@` 语法分流：Google Flow（Omni 1.2）输出 `@A01`/`@B01`；即梦/火山方舟 Seedance 输出 `@图片1` / `@Image 1` + 每段上传顺序对照行 + Seedance 2.5 关键帧首句
  - `build_pack.py` 单源 JSON 驱动双平台双语打包 + 5 道生成前机械审片闸门
  - 工程目录三区隔离：`拆解分析报告.md` + `交付/` + `_work/`（`storyboard.json` 按需生成）
  - 新增 Windows 免 Git 一键安装与更新脚本 `install.ps1`
