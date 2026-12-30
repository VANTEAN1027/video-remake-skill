# 视频精密测量与精简交付说明

所有脚本均位于本技能 `scripts/` 目录下，支持在**任意项目工作目录**通过完整脚本路径调用（将 `<SKILL_DIR>` 替换为 `SKILL.md` 所在目录，不向技能目录写入项目文件）。Python 3.9+ 即可运行。

## 零、团队工程导出标准（当前项目文件夹 + 日期产品自动编号）

为配合“每复刻一条新视频重开一个对话”的团队作业规范，所有落盘工程文件统一按以下标准导出（仅当用户当次明确指定其他路径/名称时才覆盖）：

- **保存位置**：直接保存在**当前项目文件夹（当前工作区根目录）**下，1 条视频对应 1 个独立工程目录，严禁在工作区根目录平铺多个 `*_work` / `*_交付` 散落目录。
- **命名规则**：**`MMDD-复刻<产品名>-NN`**（4 位本地月日 + `复刻<简短产品名>` + 2 位自动递增序号），例如：
  - 当天第 1 条彩带视频：`1216-复刻彩带-01`
  - 重开新对话做当天第 2 条彩带视频：`1216-复刻彩带-02`（脚本自动扫描当前项目目录顺延，绝不撞名覆盖）
  - 当天第 1 条按压瓶视频：`1216-复刻按压瓶-01`
  - 产品名自带“复刻”前缀时自动去重，不拼成 `复刻复刻彩带`；自动清理路径非法字符。
- **工程内部清晰三区结构**：
  ```text
  当前项目文件夹/
  └── 1216-复刻彩带-01/
      ├── 拆解分析报告.md       # 给团队直看：视频类型、核心表达、爆点、口播1:1中英对照、原片字幕清单
      ├── 交付/                # 纯净投产包（员工直接上传 Flow / Seedance，零中间杂物）
      │   ├── A/               # A01.png … A06.png（无损 PNG、无水印）
      │   ├── B/               # B01.png … B06.png
      │   └── 提示词.txt        # UTF-8 双平台双语提示词（含 Seedance 上传顺序对照行）
      └── _work/               # AI 工作台与返工底稿（平时无需打开，成片验收后可随时整删）
          ├── prep/            # overview.jpg、prep.json、audio.wav、transcript.txt
          ├── zoom/            # 局部放大条（最多 1–2 张，按需）
          ├── frames_A/        # 原片无损抽帧（审片拼图 A_extract_sheet.jpg 放 _work/ 下）
          ├── edited_A/        # 局部换人换景改图与左原右改验收板（qa_edit_A.jpg）
          ├── plan.json        # 驱动 build_pack.py 的单源事件清单
          └── storyboard.json  # 可选缓存：默认不写，仅明确要求复用/多版本换头测试时生成
  ```
- **同一工程返工改词**：复用原工程目录下的 `_work/plan.json` 并将输出仍指向原工程的 `交付/` 加 `--overwrite` 原地原子刷新，不伤 `拆解分析报告.md` 与 `_work/`，也不新建 `-02` 目录。

### `拆解分析报告.md` 精简标准模板（固定 4 项，零废话）

分析阶段同步落盘至 `<工程目录>/拆解分析报告.md`（约 600–1,200 字，复用拆解阶段已有结论，不额外增耗读图与推理 Token，不在报告内重复粘贴完整分镜提示词）：

```markdown
# <产品名> 视频拆解分析报告

## 1. 视频类型与核心表达
- **视频类型**：（如：痛点演示 / 视觉奇观钩子 / 开箱实测 / 对比测评 / UGC 场景种草）
- **核心表达重点**：1–3 句讲清核心卖点、受众痛点与说服路径
- **节奏概况**：总时长、分镜/切镜密度、变速特征（如有）

## 2. 爆点拆解
- **前 3 秒钩子**：具体画面、动作反差或提问如何截停划走
- **核心爆点**（3–5 条具体抓手，结合实测时刻写清视觉冲击/情绪共鸣/实证效果/节奏反差，不写空泛套话）

## 3. 口播文案 1:1 抓取与中文对照
（有口播按时间段逐句 1:1 还原原文与准确地道中文译文，注明画内/画外与语气；无口播直接写“本片无口播，仅保留环境音/交互音效/BGM”）
| 时间段 | 说话人 | 原声口播（1:1 原文） | 中文对照 |
| :--- | :--- | :--- | :--- |

## 4. 视频画面字幕与贴字清单（供后期压字参考）
（按时间段列出原片屏幕字幕、标题花字、贴纸文字及中文含义；生视频阶段一律剥离，留待后期压制；无字幕注明“无屏幕字幕”）
| 时间段 | 位置/形式 | 原片字幕文字 | 中文对照 |
| :--- | :--- | :--- | :--- |
```

## 一、上游精密测量与无损取帧（`scripts/probe_video.py`）

无论当前模型能否原生直看视频，均推荐用 `probe_video.py` 锁定精确帧号、PTS、硬切点与无损原帧（自动优先使用本机 `PyAV` / `ffmpeg` / `imageio-ffmpeg` / `Pillow`，可选用 `faster-whisper` 做本地口播转写）：

```bash
# 1. 一键建工程并前置实测（强烈推荐首选：自动在当前项目文件夹分配 MMDD-复刻<产品名>-NN，并一步出齐元数据/硬切/overview.jpg/audio.wav，有口播加 --asr）
python "<SKILL_DIR>/scripts/probe_video.py" prep "原片.mp4" --product "彩带" --asr
# 返回 JSON 中直接给出 project_dir（如 1216-复刻彩带-01）、work_dir（.../_work）与 delivery_dir（.../交付）
# 若跳过 prep（如已有截帧仅整理工程），可单独申请编号目录：
python "<SKILL_DIR>/scripts/probe_video.py" init --product "彩带"
# 仍兼容手动指定路径：prep "原片.mp4" --out "自定义目录/prep" --asr，及独立子命令 info / survey / asr

# 2. 局部逐帧/高频放大（精确定位切镜、接触、发力瞬间，整片最多 1–2 张）
python "<SKILL_DIR>/scripts/probe_video.py" zoom "原片.mp4" --start 3.80 --end 5.20 --fps 8 --out "1216-复刻彩带-01/_work/zoom"

# 3. 无损导出交付级全幅 PNG 关键帧（自动转正、零水印），同步在交付目录外生成高清审片拼图 A_extract_sheet.jpg
python "<SKILL_DIR>/scripts/probe_video.py" extract "原片.mp4" --times 0.00,1.20,2.05,3.30,4.00,5.80 --prefix A --out "1216-复刻彩带-01/_work/frames_A"
# 也支持按精确整数帧号导出：--frames 0,72,123,198,240,348

# 4. 局部换人换景验收拼图：1 张图完成 6–10 帧左原右改对照 + 分辨率/比例漂移自动检测（疑点帧可加 --crop 放大或直读原图）
python "<SKILL_DIR>/scripts/probe_video.py" grid --orig-dir "1216-复刻彩带-01/_work/frames_A" --edit-dir "1216-复刻彩带-01/_work/edited_A" --out "1216-复刻彩带-01/_work/qa_edit_A.jpg"
# 局部放大产品保护区（相对坐标 x,y,w,h）：--crop 0.2,0.3,0.6,0.5

# 5. 可选成片验收：生成原片 vs 复刻片段左右同步分屏视频与 6 节点对比拼图
python "<SKILL_DIR>/scripts/probe_video.py" compare "原片.mp4" "复刻A段.mp4" --start 0 --end 6 --out "1216-复刻彩带-01/_work/qa_A"
```

- `overview.jpg`、`zoom`、`<前缀>_extract_sheet.jpg` 与 `grid` 对照板均仅用于分析验收，自动隔离存放，**严禁放入最终交付图片目录**。
- `extract` 输出的 `extracted.json` 会记录每张 PNG 的实际解码 `pts` 与 `frame_index`，以此实测值回填事件表，切勿手动凑整。
- **零降质省 Token 纪律**：每条新视频优先用 `prep` 一轮拿到全套实测数据；多帧核验先看高清拼图再对高风险/疑点单帧直读无损 PNG；一条视频建议独立新会话处理，同款爆款换多套人设/场景时直接复用 `storyboard.json`。

### Codex 五条降耗纪律

1. 视频理解、ASR、放大条、批量改图在异步完成后一次收取结果。禁止 1 秒试探、空查目录与文件大小、抢读未完成状态。等待期间可写已确定的时间表、`plan.json` 与拆解报告。
2. 对话已附技能正文时免重复整读。三份参考各按缺口分别读一次，**不拼包读取多份长文档与外部技能致截断补读**；读过本页后不再重复调用 `zoom`/`grid`/`protect-blend`/`build_pack` 的 `--help`，真实报错仅查相关位置附近约 30 行。禁止整读脚本或回读整份 `提示词.txt`。打包默认执行 `--strict-lint`，只检查异常行。
3. 优先用总览、最多两张放大条、抽帧拼图和一张左右对照板。先单看一张基准，改图直接传本地 `referenced_image_paths`，**禁止为检查返回对象把原图拆成多轮串行空调 `view_image`**（若宿主确需预检则单轮并发完成）。单次全幅审图至多两张，通常只对 1–3 帧追加局部或原图。已有本地片源及联系表时禁止再切十个短窗口。
4. 原片商品贴回与恢复分辨率使用下方 `protect-blend`，不现场开发临时合成脚本；**若首轮验收仅 1–2 帧有边缘色块或局部瑕疵，仅单帧重跑命中帧（`--orig/--edit/--out`），禁止把已通过的全套 12 张全部重做一遍**。
5. 有口播或特殊要求用 `prep "原片.mp4" --product "<产品>" --asr` 一次前置自检。保留 `cut_candidates`，`secondary_peaks` 从主切镜间隔外按分数降序补充最多 8 个相隔至少 `--min-cut-gap` 的帧差候选，峰值须结合画面判断；**禁止再分多轮手写全片重解码帧差脚本**（确需补查局部字幕切换最多 1 轮）。终端仅展示句级稿与路径，完整逐词时间见 `transcript.json`，句稿见 `transcript.txt`。若 ASR 失败，检查 `prep.json` 的 `asr.ok` 和错误，保留总览与探测结果，可单独运行 `asr "原片.mp4" --out "<工程>/_work/prep"`。

### 原片保护区合成与复核

在工程根目录运行，输出放到 `_work`，确认通过后让 `plan.json` 引用合成结果。命令写法兼容 PowerShell 5.1。

```powershell
python "<SKILL_DIR>/scripts/probe_video.py" protect-blend --orig-dir _work/frames_A --edit-dir _work/edited_A --out-dir _work/protected_A --bottom-rows 570 --zones _work/zones.json --feather 12
python "<SKILL_DIR>/scripts/probe_video.py" protect-blend --orig _work/frames_A/A03.png --edit _work/edited_A/A03.png --out _work/protected_A/A03.png --bottom-ratio 0.30 --zones _work/zones.json
```

`zones.json` 用原帧文件名去扩展名作为键。下例坐标仅示范格式，实用时按原片和改图共同确认，避免把旧人物、原片文字贴回。

```json
{
  "A03": {"units":"pixels","rects":[[655,995,716,1048]],"polygons":[[[40,1200],[170,1120],[180,1220]]]},
  "A04": {"units":"normalized","rects":[[0.10,0.72,0.32,0.85]]}
}
```

- 同名匹配以改图目录为准，可仅放待返工图。每张必须有非空保护区。底部行数和比例二选一，可与区域取并集，也可只传区域。比例按原高乘积取最近整数，至少一行。
- 原图左上为原点，矩形右下边不含，多边形边界包含。默认 `auto` 对每个图形独立判断，全部数值在 0–1 时按归一化坐标，否则按像素。像素值恰好全为 0 或 1 时显式指定 `pixels`。
- 先以 LANCZOS 等比缩放并居中裁边。输出原分辨率 RGB PNG，禁止覆盖输入。保护区外默认约 12 像素羽化，传 0 为硬边。回执为 JSON 数组，逐张检查 `ok`、三组尺寸、核心区 `core_exact_pct` 和整图 `whole_exact_pct`。核心区解码后 RGB 须 100% 相同。整图比例只描述像素匹配，不能证明商品边缘无重影。遇到失败返回非零，逐张检查错误，验收仍须看图。

## 一·5、按需缓存：轻量 `storyboard.json`（默认不写，仅复用/多版本测试时生成）

**默认一次性复刻任务不落盘 `storyboard.json`**（节省输出 Token）。仅当用户在对话中明确说明要**重复复用同一拆解、做多套人物/场景版本、或做前 3 秒换头测试**时，才在 `<工程目录>/_work/` 保存一份精简 `storyboard.json`（键名带 `~` 表示推断，不带 `~` 表示实测可见），避免后续重复拆片：

```json
{
  "source": { "file": "原片.mp4", "width": 1080, "height": 1920, "fps": 60.0, "frame_count": 722, "duration": 12.0333 },
  "overall": {
    "hook_0_3s": "0–3秒视觉/痛点钩子与留存机制",
    "script_structure": "钩子 → 痛点 → 演示证据 → 结尾收束",
    "pacing_and_speed": "各镜时长与原片变速曲线（如 S3 1.0x→0.35x）",
    "voiceover_style~": "原声语气、语速与停顿特征",
    "overlays_to_strip": ["顶部白色描边字幕", "底部贴纸", "右上角平台水印"]
  },
  "shots": [{
    "id": "S01",
    "frames": [0, 90],
    "time": [0.0, 1.5],
    "speed": "1.0x",
    "shot_camera": "近景平视，手持微晃固定",
    "lighting_color": "自然午后户外日光，真实通透",
    "subject_action": "动作与物理交互链（A → B → C）",
    "product_state": "产品外观、固定端、运动端与关键卖点状态",
    "voiceover": { "speaker": "女主", "in_frame": true, "line": "原句或待替台词" },
    "asset_action": "keep_original_frame | local_edit_person_scene"
  }]
}
```

- `frames` 使用左闭右开整数帧区间 `[start_frame, end_frame)`，相邻镜头严格无缝，合计等于原片总帧数。
- `asset_action` 标明每镜是直接保留原片无损产品帧（`keep_original_frame`，如无正脸特写），还是保护产品区做局部换人换景（`local_edit_person_scene`）。

## 二、下游校验与精简交付（`scripts/build_pack.py`）

只要文字时直接在聊天按段与平台分块输出，无需跑打包脚本。完整交付时用一份 UTF-8 JSON 事件表驱动：脚本自动计算段内相对时码、校验平台图片数与跨段无缝连续、检查段内帧去重，并生成每段图片目录和一份 UTF-8 `提示词.txt`（零第三方依赖）。

```json
{
  "title": "按压瓶实拍复刻",
  "aspect": "9:16",
  "platforms": { "Flow": "Ingredients (Omni 1.2)", "Seedance": "全能参考" },
  "segments": [{
    "source": [6, 14],
    "intro": [
      "自然日光窗边桌面手持实拍特写，浅景深，真实皮肤与玻璃材质纹理。",
      "Handheld live-action close-up on a sunlit wooden tabletop with soft window light from the left, shallow depth of field, and authentic skin and glass textures."
    ],
    "events": [
      [6,    "起镜",     null,    "瓶身直立于桌面，手从画面右侧自然入画。", "The bottle stands upright on the table as a hand enters naturally from the right."],
      [7.2,  "指尖接触", "1.png", "以 {tag} 锁定瓶身比例与食指落点，指尖轻搭泵头。", "Match {tag} for bottle proportions and fingertip placement as the index finger rests on the pump."],
      [8,    "开始下压", "2.png", "平滑过渡到 {tag} 的下压行程，泵头沿瓶轴竖直下移，瓶底贴桌不动。", "Transition smoothly to {tag} as the pump presses straight down along the axis while the base stays planted."],
      [9.3,  "出液",     "3.png", "对齐 {tag} 的出液状态，乳液从左侧喷嘴连续流出。", "Match {tag} as lotion flows smoothly out of the left nozzle."],
      [10,   "落点",     "4.png", "对齐 {tag} 的落点位置，乳液稳稳落在左手掌心。", "Match {tag} as the lotion lands cleanly in the open left palm."],
      [11.1, "松手",     "5.png", "对齐 {tag} 的松手姿态，食指抬离泵头。", "Match {tag} as the index finger lifts off the pump."],
      [13.8, "复位",     "6.png", "对齐 {tag} 的终态，泵头自然弹回原位。", "Match {tag} as the pump springs back to its resting height."],
      [14,   "收尾",     null,    "左手掌心平稳停顿展示用量至段末。", "The open palm holds steady to display the lotion amount until the end."]
    ],
    "constraints": [
      "瓶底全程贴桌无滑动，禁止重复按压，无屏幕字幕与水印，仅保留真实环境交互声。",
      "Keep the bottle base planted with no sliding and no second press. Pure clean footage with no on-screen captions or watermarks, natural ambient interaction sound only."
    ]
  }]
}
```

### 字段与校验规则
- `source`：原片起止秒 `[S, E]`。`events` 每行依次为 `[原片绝对秒数, 动作短名, 图片路径或null, 中文画面句, 英文画面句]`。按实测顺序覆盖首尾，切镜与无图过渡用 `null`。
- **自然锚定与平台原生 `@` 输出**：在 `zh`/`en` 中写 `{tag}` 占位符时，脚本会自动按各平台官方原生语法渲染，使句式自然且精准表达该图职责（未写 `{tag}` 时自动前缀插入；中英文句内勿手写重复开头时码或 `@`）：
  - **Google Flow（Omni 1.2）**：固定输出项目内图片文件名（`@A01`、`@A02`…第二段 `@B01`、`@B02`…），直接匹配 Flow 官方 `@<素材名>` 机制。
  - **即梦 / 火山方舟 Seedance**：默认 `"seed_style": "index"`（匹配官方按上传顺序序号识别机制），每段中文主稿输出 `@图片1`…`@图片N`、英文对照输出 `@Image 1`…`@Image N`（第二段自动从 1 重新计数），并在首句自动前置官方关键帧对齐句式「以图片1至图片N的顺序作为关键帧」，同时在每段 Seedance 提示词上方自动输出一行 **`Seedance 上传顺序对照：@图片1=B01.png  @图片2=B02.png ...`**，彻底消除多段上传混淆。仅当对接特殊自定义前端需文件名时，才在顶层显式设 `"seed_style": "name"`。
- `intro` 与 `constraints` 为 `[中, 英]`，可用 `FlowIntro`、`SeedanceIntro`、`FlowEnd`、`SeedanceEnd` 按平台单独覆盖。
- **张数硬分档与段间衔接**：脚本按每段实测时长 `D` 自动校验 5 档锁定关键帧数：**≤4s 锁 3 张**、**4–6s（不含 6s）锁 5 张**、**6–9s（含）锁 6 张**、**9–12s（含）锁 8 张**、**12–15s（含）锁 9 张**（少于对应档位会硬报错，多于对应档位会在审片闸门提示偏多；确有静帧例外用段内 `exception` 说明）；同时校验平台上限——Flow Omni 1.2 上限 10 张，Seedance 默认按兼容基线校验上限 9 张（若 `platforms.Seedance` 明确标明 `2.5-flash` 自动放宽至 10 张、标明 `2.5` 自动放宽至 30 张）。多段（A/B/C…）从第 2 段起须显式标注 **`"boundary": "cut"`**（真实硬切/换景/转场，B01 不等于上段尾图，可并发生成）或 **`"boundary": "continuous"`**（等价于旧 `"join": true`，同镜连续不得不拆时，强制上段尾图距段末 ≤0.10s、本段首图在 `0.00s` 且与上段尾图字节完全一致；`提示词.txt` 会自动输出串行尾帧接力提示）。非连续跳段时设 `"discontinuous": true`。换人/换景任务可在顶层或段内标 `"edited": true`，确为 100% 满屏纯品微距免改帧填入 `"raw_ok_frames": ["A03"]`（某段不需改图时可设 `"edited": false`）。
- **生成前机械审片闸门（内置，0 Token 本地运行）**：运行 `build_pack.py` 时会自动执行 7 项轻量机械质检并打印 `[LINT]` 报告（不阻断合法例外；加 `--strict-lint` 可在发现任何隐患时强制报错拦截，加 `--no-lint` 可静默跳过）：
  1. **提示词内部自相矛盾闸**（如段尾禁文字/招牌却在正文要求亮灯招牌、或禁闭口又写说话）
  2. **后期包装词 & Flow 敏感词泄漏闸**（自动排除否定句，精准拦下非禁令句里误混入的花字/贴字/水印，以及 Flow 英文稿里的 `shoot`/`whip`/`erupt`/`explode`/`fireworks`/`TikTok`）
  3. **跨段台词复读闸**（可在段落 JSON 填可选 `"voiceover"` 字符串，或自动扫描引号台词，拦截相邻段 ≥6 字首尾重叠或同句重复分配）
  4. **多人 / 左右对比 / 物品递接防漏提醒**（检测到对应场景时检查是否写明了人数上限、左右手分工、松手撤离）
  5. **多图唯一数量 & 分档超张提醒**（5+ 图段检查“同一件/同一套产品、全程唯一”声明；拦截超出 5 档时长标准的冗余加图）
  6. **多段边界与假硬切断档闸**（提醒 B/C… 段显式标注 `boundary`，并拦截未开连续共帧却在段首写“延续上段画面”的断档陷阱）
  7. **原帧未改偷渡闸（0 Token SHA-256）**：自动与 `_work/frames_*` 原截帧比对文件字节指纹；在换人/换景任务（显式 `"edited": true` 或自动检出同项目已混杂改图与原截图）中，拦下未经 `raw_ok_frames` 显式放行的原视频截图；**绝不误伤任何已改图或 `protect-blend` 合成图**。
- **运行命令**：
  ```bash
  # 方式 1（标准全流程）：直接输出到本次工程目录的 交付/ 子目录
  python "<SKILL_DIR>/scripts/build_pack.py" "1216-复刻彩带-01/_work/plan.json" "1216-复刻彩带-01/交付"
  # 方式 2（直接打包/未先跑 prep）：自动在当前项目目录分配 MMDD-复刻<产品名>-NN/交付（也可在 plan.json 顶层填 "product" 字段）
  python "<SKILL_DIR>/scripts/build_pack.py" "plan.json" --product "彩带"
  # 同工程改词重跑原地刷新交付目录（不新建编号）：加 --overwrite
  # 开启严格审片拦截（任一 [LINT] 项未修直接报错退出）：加 --strict-lint
  # 仅当用户明确要求时：加 --html 输出离线复制页，或加 --zip 额外打包
  ```
- 脚本只做结构、去重、平台上限、原帧偷渡与时码校验，不能替代肉眼核对图内动作与产品保护区。不要把清单 JSON、联系表、候选废帧或脚本放入 `交付/` 目录。

## 三、每周团队复刻用量一键脱敏打包（`scripts/export_weekly_audit.py`）

用于团队定期汇总本项目文件夹下近期（默认近 6 天，适配大周 5 天与小周 6 天）的复刻工程与对应 Codex 对话消耗记录，自动脱敏并跳过原视频/图片二进制，仅输出轻量 ZIP（含 `00_本周复刻用量汇总表.csv` 与脱敏明细 JSON）：

```powershell
python "<SKILL_DIR>/scripts/export_weekly_audit.py" --days 6
# 可选：--workspace "<项目文件夹>" --days 14 或 --all --name "<员工名>"
```
