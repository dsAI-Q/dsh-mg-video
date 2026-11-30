# dsh-mg-video

用**一份 JSON 清单**渲染 MG 动画视频。全程本地：Pillow 逐帧画，ffmpeg 编码，音轨用 numpy 合成。不调用任何在线服务、不需要 API key、不做 AI 生成画面。

> 为什么不用 AI 视频模型：MG 的信息层是**文字和数字**。扩散模型会把数字画成鬼画符、把中文字形画歪。信息层必须用图元精确绘制——这是这个项目的前提假设，也是它唯一不能妥协的地方。

```
清单 JSON ──▶ 逐帧渲染（Pillow）──▶ 音轨合成（numpy）──▶ 编码（ffmpeg）──▶ mp4
```

## 能力一览

| 类别 | 内容 |
|---|---|
| 模板 9 个 | 标题卡 `title`、数字卡 `number`、对比卡 `compare`、流程卡 `flow`、时间轴卡 `timeline`、要点卡 `bullets`、引用卡 `quote`、截图卡 `shot`、落版 `end` |
| 背景层 5 个 | 光斑 `bokeh`、点阵波 `grid`、星流 `star`、旋转光束 `rays`、极光 `aurora` |
| 转场 5 个 | 甩镜 `whip`（带扫光带）、圆形擦除 `circle`、像素块 `mosaic`、上推 `slide`、墨迹 `ink` |
| 文字动效 | 词块弹入、渐变扫光、波浪、打字机、描边生长（乱码锁定只用于非数字） |
| 截图动图 | 两矩形间缓动弹（推近/平移）、聚光灯压暗、四角取景框、细边框、箭头、贴片标签、扫描光带、圆形放大镜、沿路径流动光点 |
| 音频 | 程序化和弦垫 + whoosh / tick / thud，可与原声混音（人声 −18.5 dB 标准） |
| 画布 | 1920×1080 / 1080×1920 / 任意，1.25 倍超采样后缩回 |

## 安装

需要三样东西：

```bash
# 1. Python 3.9+，装 Pillow 和 numpy
python -m pip install pillow numpy

# 2. ffmpeg 在 PATH 里（或设 MG_FFMPEG 指向可执行文件）
ffmpeg -version

# 3. 这个包
npm i -g @dsai-q/dsh-mg-video     # 或者直接 npx
```

自检：

```bash
mgvideo doctor      # Python / Pillow / numpy / ffmpeg 是否齐
mgvideo selftest    # 29 条回归断言（seg 归一化、漏边、空段、字幕越界、单段补丁、模板包、MCP…）
```

`selftest` 不是摆设：每一条断言都对应一个真实修过的缺陷，改动后先跑它。

## 快速开始

```bash
mgvideo check examples/spec-demo.json          # 先看时间表，不渲染
mgvideo lint  examples/spec-demo.json           # 体检：字幕越界/时间窗/帧不对齐，有问题退出码 1
mgvideo render examples/spec-demo.json -o demo.mp4 --keep-frames
mgvideo lint  examples/spec-demo.json --video demo.mp4   # 成片体检：空白段/峰值/时长
```

## 改一版不用整片重渲

agent 干活最容易卡在「改一句字幕要等四分钟」。这三条命令把它拆开：

```bash
# 1) 看清单：每个场景有哪些层（背景/内容/冲击/字幕/chrome），z 序和起止秒
mgvideo layers spec.json --out layers.json

# 2) 只重渲第 3 段，拼回已渲好的其余帧（需要上一次 render --keep-frames 留下的帧目录）
mgvideo patch spec.json --scene 3 --set "caption.text=换一句" --frames-dir frames -o out.mp4
#    值按 JSON 解析，所以数字/布尔/数组都能写：--set duration=3.5 --set impact.at=0.6

# 3) 查某一时刻画面（像素级核对，不用整片渲染）
mgvideo frames --spec spec.json --at 12.5 --out stills
```

`patch` 的前提是帧目录里已经有整片所有帧，缺帧会直接报错、不会拼出半条片；
拼完时长与整片一致，其余场景的帧一个字节都不动。

## 只渲一小段：--range

校对细节时不用整片渲一遍：

```bash
mgvideo render spec.json -o clip.mp4 --range 12.5:18     # 只出这 5.5 秒
```

音轨是从整片混音里裁出来的，不是重新合成一遍——所以增益与淡入相位跟整片一致，
不会在片段开头突然淡入。

## 配音：按自然段合成，字幕跟着声音走

**别一句一条合成。** 逐句独立合成会让每句重新起调、句间没有连接语气，听着像念词条。
按自然段整段合成，连读和停顿由模型自己带；字幕时间反过来从录音里求：

```bash
# 1) 写三段口播（自然说话，带连接词），指定每段起点
cat > paras.json <<'EOF'
[{"start": 0.4, "text": "先说三个数字：竖版 3:4，零点六百万像素，本地单卡。……"}]
EOF

# 2) 整段合成 + 用 whisper 对录音做对齐，反推字幕时间
mgvideo voice --ref 音色.mp3 --paras paras.json --total 35.57 \
              --out voice.wav --cues caps.json

# 3) 可选：把字幕写回 spec 的 scenes[].caption
mgvideo voice --ref 音色.mp3 --paras paras.json --total 35.57 \
              --out voice.wav --spec spec.json --write
```

要点：

- **一段一口气**：段内不切句，段与段之间留 0.15s 呼吸；只有整段超出预算才轻加速（默认上限 1.08）
- **字幕来自转写**：每段配好音立刻转写，用真实停顿把句子映射到时间轴，所以字幕不会领先或落后声音
- **嘴型文案**：句子写成人话（「但你看，睫毛、唇纹、眼白的高光，全都在」），不要写成术语条
- 音量按整段 −19 dB 归一 + 软限幅（只压尖峰）——线性压峰会让人声整体听薄 5 dB 以上

## 自动字幕（已有录音时用）

```bash
mgvideo captions --voice 旁白.wav --out 旁白.vtt          # 只出字幕
mgvideo captions --voice 旁白.wav --spec spec.json --write # 顺手写回 spec 的 caption
```

- 全本地，用本机 whisper（ComfyUI 那套权重），不联网
- 默认**保留 spec 里已有的文案，只按识别结果补时间**；要连文案一起覆盖加 `--overwrite-text`
- 长句会按标点拆成多条，每条默认不超过 24 字（`--max-chars` 可调）
- 转写要 torch，而引擎自带的 venv 里没有：命令会自动找到 ComfyUI 的 Python 重跑一次，
  也可以用 `--comfy` 或 `MG_ASR_PYTHON` 指定

## 模板包：第三方也能加模板

一个模板包就是一个普通文件夹：

```
my-pack/
  manifest.json   必填：name / version / description；可选 author / params / preview
  render.py       必填：def render(img, sc, p, ctx)
  preview.png     可选
```

```bash
mgvideo templates list                          # 内置 9 个 + 已加载的包
mgvideo templates validate examples/packs/wave  # 校一个包，哪条不合规点哪条
```

扫描路径：`MG_TEMPLATE_PATH`（多个用系统路径分隔符）+ 仓库内 `templates_packs/` + `examples/packs/`。
仓库里自带一个 `examples/packs/wave` 作为样板。目录名必须和 `manifest.name` 一致。

## 接别的 agent：MCP

不是 DSH 的客户端（Claude Code、Codex、Cursor、Claude Desktop）直接用 MCP：

```bash
mgvideo mcp              # stdio JSON-RPC，接到任何支持 MCP 的客户端
mgvideo mcp --selftest   # 不开交互，跑一遍 initialize → tools/list → tools/call
```

暴露 7 个工具（render / check / lint / layers / patch / frames / captions）和两个资源
（`mgvideo://spec`、`mgvideo://layers`）。工具名与 DSH 插件里的 `mg_*` 一致，提示词可以复用。

清单长这样（节选）：

```json
{
  "size": [1920, 1080],
  "fps": 30,
  "background": "bokeh",
  "transition": "whip",
  "chrome": { "brand": "我的频道", "chapter": true },
  "audio": { "bgm": true },
  "scenes": [
    { "template": "title", "duration": 3.0, "background": "rays", "transition": "none",
      "title": "这不是剪出来的", "subtitle": "是排出来的", "caption": "一份清单，就是一部片。" },

    { "template": "number", "duration": 6.0, "label": "市值",
      "from": -40, "to": -38, "unit": "%",
      "ratio": 0.40, "ratio_to": 0.38,
      "bars": [{ "label": "原值", "top": "100" }, { "label": "现值", "top": "62" }],
      "note": "十块钱，只剩六块" }
  ]
}
```

改文案 = 改 JSON，不碰代码。渲染一版 1080p 大约 **0.25 秒/帧**（单核），30 秒的片子约 3–4 分钟。

## 9 个模板怎么填

| 模板 | 关键字段 | 说明 |
|---|---|---|
| `title` | `title` `subtitle` `kick` | 大字淡入上滑，副标后到 |
| `number` | `value` 或 `from`/`to`，`unit` `label` `note`，可选 `bars`+`ratio` | 有 `bars` 时大数字自动上移，避免和柱顶标签撞 |
| `compare` | `left`/`right` 各含 `title` `value` `note` `color`，`note` | 左右两卡 + 中间虚线 + 底部结论 |
| `flow` | `steps`（3–5 个字符串）`label` | 节点逐个亮起，连线生长 |
| `timeline` | `events[]` 每项 `at` `label` | 横轴推进，事件点上下交替弹出 |
| `bullets` | `title` `items[]`（字符串或 `{text,note}`） | 序号胶囊 + 逐条进场 |
| `quote` | `text` `by` | 逐字浮现 + 下划线生长 |
| `shot` | `frames_dir` `crop` `marks[]` | 截图卡，见下节 |
| `end` | `lines[]` `note` | 落版三行 |

每段还能加：`background`、`transition`、`transition_duration`、`chapter`（右上角章名）、`caption`（底部字幕）、`impact`（冲击效果）、`shake`。

## 截图卡：把录屏做成「会动的重点」

分析 ComfyUI 工作流这类画面密集的录屏时，全屏看不清节点名，必须截局部放大再指出来。

```bash
# ① 先把要用的那 20 秒切成逐帧
mgvideo frames 录屏.mp4 --start 302 --duration 20 --out frames/src

# ② 出坐标标定图（100 px 网格），一眼读出矩形，不用猜
mgvideo calib 录屏.mp4 312 --rect "470,285,515,168"

# ③ 写进清单
```

```json
{
  "template": "shot", "duration": 8.0,
  "frames_dir": "frames/src",
  "card_w": 1200, "card_h": 675,
  "crop": [[0, 0, 1920, 1080], [330, 265, 780, 439]],
  "move_until": 1.0,
  "marks": [
    { "type": "brackets", "rect": [409, 306, 580, 289], "from": 0.05, "to": 0.35,
      "color": "gold", "text": "① 高噪声" },
    { "type": "scan", "rect": [449, 419, 502, 37], "from": 0.30, "to": 0.55 },
    { "type": "arrow", "rect": [449, 629, 502, 36], "from": 0.55, "to": 0.75,
      "color": "cyan", "dx": 180, "dy": 120 }
  ],
  "panel": { "lines": [{ "text": "两个都要加载", "color": "gold", "size": 54 }] }
}
```

- `crop` 给两个矩形时，镜头会在它们之间缓动弹（推近 / 平移）
- `marks[].rect` 用**原片坐标**，会自动按当前裁剪框换算到卡片里
- `panel` 是右侧文字面板，和截图卡片各自一块底，永远不压字

## 音轨

`audio` 字段三种用法：

```json
{ "bgm": true }                                  // 只有程序化和弦垫 + 音效
{ "bgm": true, "voice": "我的录音.wav" }          // 人声 + 垫底（人声 −18.5 dB 标准）
{ "bgm": false }                                  // 静音
```

有 `voice` 时按 **人声主体 −18.5 dB、峰值 ≤ −3 dB、铺底 −29 dB** 混。
这套数字是实测出来的：用峰值归一会让不同素材之间响度差 2 dB 以上，听起来一会儿厚一会儿薄。

## 并行与提速

单核 0.25 秒/帧。三种并行：

```bash
# 多进程（受限环境自动退回单进程，不会中断）
mgvideo render spec.json -o out.mp4 --workers 8

# 分片：开 4 个终端各跑一份（只出帧不编码），最后统一编码
mgvideo render spec.json -o out.mp4 --shard 0/4 --keep-frames --frames-dir frames
mgvideo render spec.json -o out.mp4 --shard 1/4 --keep-frames --frames-dir frames
mgvideo render spec.json -o out.mp4 --shard 2/4 --keep-frames --frames-dir frames
mgvideo render spec.json -o out.mp4 --shard 3/4 --keep-frames --frames-dir frames
mgvideo encode spec.json --frames frames -o out.mp4

# 按段切：两个进程各渲一半，切法互不相交（3:5 = 第 3、4 段，右边界不含）
mgvideo render spec.json -o out.mp4 --scene-range 1:3 --frames-dir frames
mgvideo render spec.json -o out.mp4 --scene-range 3:9 --frames-dir frames
```

**按段切和按帧取模切是两种切法，别混着用**：`--shard` 是按帧号取模，两个分片会同时写同一段的相邻帧；`--scene-range`
是按整段分，两个进程绝不会碰同一帧。真正的并发写冲突只会发生在「两个进程写同一帧」，
所以要么全用 shard，要么全用 scene-range。两种都只出帧、不编码。

## 在 DSH 里当插件用

这个包同时是一个 DSH 插件 bundle（`package.json` 里声明了 `dsh.bundle`）。装上后 agent 直接有七个工具：

| 工具 | 作用 |
|---|---|
| `mg_render` | 清单 → mp4（可 `--shard` / `--scene-range` 分段并行） |
| `mg_check` | 校验清单、打印时间表 |
| `mg_lint` | 渲染前/成片后体检，有错误退出码 1，可当流水线的闸门 |
| `mg_layers` | 输出分层清单 JSON（agent 改内容不看像素） |
| `mg_patch` | 只重渲第 N 段并拼回整片 |
| `mg_frames` | 从视频切逐帧 / 按 spec 导单帧 |
| `mg_calib` | 出坐标标定图 |

配套的 `SKILL.md` 是给 agent 看的工作流说明（怎么选题、怎么拆屏、怎么验收）。把它放进 skills 目录，agent 就知道什么时候该用这套东西、哪些坑不能踩。

## 设计取舍

**为什么是 Pillow 逐帧，不是 After Effects / Remotion / Fotor**

- 时间精度到 1/30 秒，所有动效都是显式函数，可复现、可 diff
- 改一个像素级细节只改一行，不用开图形界面、不用等导出
- 无 GPU 依赖，一台普通机器就能跑；渲染速度和画质完全成正比且可预测
- 代价是**没有现成模板市场**。所有版式都得自己写——这也是本仓库攒了 9 个模板 + 5 背景 + 5 转场的原因

**为什么模板化，而不是「一句话生成」**

模板不聪明，但它不犯蠢：数字不会错、字不会乱码、版式不会崩、改一个字段就重渲。教学类视频 80% 的画面就是「一句一卡」，模板化恰好对得上这种结构。

## 已知边界

- **版式以 1080p 为基准等比缩放**：`size` 改成 720p / 1440p / 9:16 时，字号、间距、圆角都按输出高度等比缩，1080p 与竖屏 1080×1920 是设计基准。极端纵横比（比如 4:1 横幅）没调过，需要自己看一遍
- 中文排版依赖系统字体：Windows 用 Noto Sans SC / 微软雅黑，macOS 用苹方，Linux 需要装 Noto CJK。找不到字体会退化到默认字体，中文会缺字
- 极限分辨率靠裁剪放大：从 1080p 裁 800 px 宽放到 1200 px 会发虚，代码里补了一次 unsharp，但**素材分辨率仍是上限**
- 复杂的三维、粒子、流体效果不在这套范围内——那是 AI 视频模型或专门渲染器的活
- 一条片子的版式需要有人设计。模板解决「不要每次重画」，不解决「好不好看」

## 许可

MIT。模板、动效、音频合成的写法都随你改、随你用，商用也行。

---

更多：
- [SKILL.md](SKILL.md) —— 给 agent 的工作流（选模板、拆段、验收）
- [PITFALLS.md](PITFALLS.md) —— 20 条踩过的坑，每条都是花时间换来的
