# SubLens

自动识别视频的**字幕轨 / 音轨**，把字幕翻译成中文。默认优先使用内嵌文本字幕（质量最高、速度最快）；没有文本字幕时，自动用 Whisper 做语音识别，再调用谷歌翻译。

## 功能

- 自动探测 MKV / MP4 / AVI 等容器的音轨、字幕轨、语言、声道、默认轨
- 自动挑选源语言字幕轨（如 `eng`），支持多语言字幕
- 提取内嵌 SRT / ASS 字幕；ASS 自动转 SRT
- 没有文本字幕时，自动选音轨并用 faster-whisper 识别（GPU 优先，CPU 兜底）
- 谷歌翻译：免费 Web 接口（无需 Key）或官方 Cloud Translation API（需 Key）
- 批量翻译 + 并发 + 自动重试 + SQLite 本地缓存（重跑不重复花钱/请求）
- 输出中文 SRT、中英双语 SRT；可选用 ffmpeg 把字幕封装进 MKV（音视频直接复制，不重编码）
- 断点续跑：语音识别结果和翻译结果都会缓存

## 环境要求

- Windows 10/11，Python 3.10+
- ffmpeg（已放在 `E:\repository\SubLens\tools\ffmpeg.exe`）
- 可选：NVIDIA GPU（CUDA），用于加速语音识别

## 安装

```powershell
cd E:\Code\电影字幕翻译\SubLens

# 基础依赖
python -m pip install -r requirements.txt

# 可选：Windows + NVIDIA GPU 加速（会安装 cuBLAS/cuDNN DLL）
python -m pip install -r requirements-gpu.txt

# 检查环境
python -m sublens doctor
```

`doctor` 会检查 ffmpeg、PyAV、faster-whisper、CUDA 和谷歌翻译连通性。

## 网页版（推荐）

双击 `web.bat`，或者：

```powershell
python -m sublens web
```

浏览器打开 <http://127.0.0.1:8765/>。

![SubLens 网页版](docs/web-ui.png)

网页版可以：

- 扫描任意媒体目录（支持 UNC 路径），搜索片名
- 查看视频的音频/字幕轨，自动标注文本字幕和图形字幕，并推荐最佳轨道
- 可手动指定字幕轨/音轨，或保持自动选择
- 选择识别模式、Whisper 模型、目标语言、并发数
- 启动/排队/取消翻译任务，实时查看阶段、进度和日志
- 直接下载生成的 SRT，或打开视频所在目录
- 一次只跑一个任务，避免多个 Whisper/ffmpeg 同时抢 GPU 和磁盘

常用参数：

```powershell
python -m sublens web --port 8765
python -m sublens web --root "\\NAS\media\links\电影" --root "D:\Movies"
python -m sublens web --host 0.0.0.0   # 允许局域网访问，注意安全
```

默认只监听 `127.0.0.1`，不需要登录，适合本机使用。

## 本地模型翻译（Qwen 等）

除了谷歌翻译，SubLens 现在支持 **OpenAI 兼容的本地模型**（LM Studio、llama.cpp server、Ollama、vLLM）。
网页版把“翻译引擎”切到“本地模型（OpenAI 兼容）”，填模型 id、服务地址和批量即可；
命令行使用 `--provider local --local-url http://127.0.0.1:1234/v1 --local-model "<id>"`。

详细步骤、Qwen4-35B-A3B 在 24GB 显存上的加载参数和效果优化见 [docs/local-qwen.md](docs/local-qwen.md)。

## 快速使用

### 一键脚本

把视频文件拖到 `run.bat` 上，或双击后把路径粘贴进去。

### 命令行

```powershell
# 只看轨道信息
python -m sublens probe "D:\Movies\movie.mkv"

# 自动模式：有文本字幕就翻译字幕，没有就语音识别
python -m sublens run "D:\Movies\movie.mkv" --bilingual

# 强制语音识别（例如只有 PGS 图形字幕）
python -m sublens run "D:\Movies\movie.mkv" --mode asr --model large-v3

# 指定音轨/字幕轨
python -m sublens run "D:\Movies\movie.mkv" --subtitle 3
python -m sublens run "D:\Movies\movie.mkv" --mode asr --audio 1

# 翻译完成后把中文字幕封装进新 MKV
python -m sublens run "D:\Movies\movie.mkv" --bilingual --mux

# 只翻译已有 SRT
python -m sublens translate "D:\Movies\movie.en.srt" -o "D:\Movies\movie.zh.srt" --bilingual

# 把已有 SRT 封装进视频
python -m sublens mux "D:\Movies\movie.mkv" "D:\Movies\movie.zh.srt"
```

### 本次影片

```powershell
python -m sublens run "\\NAS\media\links\电影\欧美电影\生化危机：爆发夜 (2026)\生化危机：爆发夜 (2026) - 1080p.mkv" --bilingual
```

该 MKV 内嵌了 `eng` 字幕轨，程序会自动选中并翻译，输出：

- `生化危机：爆发夜 (2026) - 1080p.zh.srt` — 纯中文
- `生化危机：爆发夜 (2026) - 1080p.zh-en.srt` — 中英双语

## 工作流程

1. **探测**：PyAV 读取容器、时长和所有流，识别语言、声道、默认/强制标记。
2. **选轨**：
   - 字幕：优先与源语言匹配的文本字幕，排除图形字幕和强制轨。
   - 音轨：优先源语言、默认轨、多声道，排除评论音轨。
3. **取源字幕**：
   - 有文本字幕 → ffmpeg 提取为 SRT（最快、最准）。
   - 没有 → ffmpeg 提取 16kHz 单声道 WAV → faster-whisper 识别 → 合并碎片。
4. **翻译**：谷歌翻译免费接口，多条文本用 `@@@` 分隔批量提交；如果谷歌吞掉分隔符导致行数不一致，自动退回逐条翻译。结果写入 SQLite 缓存。
5. **排版**：中文按 22 字/行、最多 2 行折行；双人对话（两行都以 `-` 开头）分开翻译；规范化中文标点；保留斜体。
6. **输出**：UTF-8 SRT；可选 `ffmpeg -c copy` 封装字幕轨。

## 参数说明

| 参数 | 说明 |
| --- | --- |
| `--mode auto\|subs\|asr` | `auto` 有文本字幕就翻译，否则语音识别；`subs` 强制字幕；`asr` 强制语音识别 |
| `--source-lang` | 源语言，默认 `auto`（从轨道语言推断，推断不出则让谷歌自动检测） |
| `--target-lang` | 目标语言，默认 `zh-CN`，可改 `zh-TW` |
| `--subtitle N` | 指定字幕轨索引（`probe` 可看） |
| `--audio N` | 指定音轨索引 |
| `--model` | Whisper 模型，默认 `large-v3`；CPU 可用 `medium`/`small` 提速 |
| `--device auto\|cuda\|cpu` | 识别设备，默认自动 |
| `--compute-type` | `auto` / `float16` / `int8` / `int8_float16` |
| `--workers` | 翻译并发，默认 4；被限流时调小 |
| `--provider google\|google-cloud` | 免费 Web 接口 / 官方 API |
| `--google-api-key` | 官方 API Key，也可用环境变量 `GOOGLE_API_KEY` |
| `--bilingual` | 额外输出中英双语 SRT |
| `--mux` | 把字幕封装进 `<视频名>.zh.mkv` |
| `--out DIR` | 输出目录，默认视频同目录；不可写时回退到 `output\` |
| `--force` | 覆盖输出并重做中间步骤 |
| `--keep-work` | 保留提取的 WAV / 源 SRT |
| `--save-source` | 把源字幕另存为 `<视频名>.<语言>.srt` |

## 工具、模型与缓存位置

统一放在 `E:\repository\SubLens`（可用环境变量 `SUBLENS_HOME` 覆盖）：

```
E:\repository\SubLens\
├── tools\ffmpeg.exe          # ffmpeg 静态版
├── models\                   # Whisper 模型（首次识别时自动下载）
└── cache\
    ├── translations.sqlite3  # 翻译缓存
    └── jobs\                 # 每部影片的源字幕 / 音频中间文件
```

## 常见问题

**Q：提示 429 / 翻译很慢？**
谷歌免费接口有频率限制。把 `--workers` 调小（如 2），程序会自动退避重试；已成功的条目有缓存，重跑会跳过。

**Q：任务卡在“提取字幕 100%”，后面没有日志？**
这是旧版本在谷歌连接超时时静默重试导致的现象。现在翻译前会做一次 6 秒连通检查，连不上会立即在日志里报“无法连接谷歌翻译”，不会空转。国内网络通常需要代理/VPN：
- 网页版在“代理”里填 `http://127.0.0.1:7890`（Clash 默认端口）
- 命令行加 `--proxy http://127.0.0.1:7890`
- 或设置环境变量 `HTTPS_PROXY`

**Q：网页提示端口被占用？**
说明已经有一个 SubLens 网页服务在运行。先关闭旧的 `web.bat` 窗口，或换端口：`web.bat 8766`。新版本会拒绝重复绑定同一端口，不会再出现两个服务抢请求。

**Q：CUDA 显示不可用？**
执行 `python -m pip install -r requirements-gpu.txt`。SubLens 会自动把 `site-packages\nvidia\*\bin` 加入 DLL 搜索路径，不需要安装完整 CUDA Toolkit。没有 GPU 也能跑，会自动用 CPU。

**Q：只有 PGS 图形字幕怎么办？**
图形字幕无法直接提取文字，用 `--mode asr` 走语音识别。

**Q：翻译质量不满意？**
免费接口和官方 API 用的是同一翻译引擎，按条翻译缺少上下文；口语、俚语、专有名词（人名/机构/医疗术语）可能翻译生硬。建议先看一遍，必要时人工校对；也可以把 `--target-lang` 改成 `zh-TW` 或使用官方 API 做术语表后处理。

**Q：字幕和画面不同步？**
SRT 时间轴来自原字幕/语音识别，通常与视频一致。若片源有偏移，可用 ffmpeg 的 `-itsoffset` 调整，或在播放器里设置字幕延迟。

**Q：会不会修改原视频？**
不会。默认只新增 `.zh.srt` / `.zh-en.srt`。`--mux` 会生成新的 `.zh.mkv`，原文件保持不变。

## 目录结构

```
SubLens\
├── run.bat                 # 一键入口（拖拽视频）
├── web.bat                 # 网页版入口
├── docs\web-ui.png         # 网页版截图
├── requirements.txt
├── requirements-gpu.txt
├── pyproject.toml
├── sublens\
│   ├── cli.py              # 命令行
│   ├── media.py            # 探测 / 选轨 / ffmpeg
│   ├── srt.py              # SRT 解析、折行、时间轴
│   ├── translate.py        # 谷歌翻译 + 缓存
│   ├── asr.py              # faster-whisper
│   ├── pipeline.py         # 流水线
│   ├── config.py           # 路径配置
│   └── web\                # 网页版后端 + 前端静态文件
└── output\                 # 视频目录不可写时的输出位置
```

## 免责声明

本工具仅用于个人学习、备份和字幕制作。请遵守当地版权法规，不要传播受版权保护的内容。
