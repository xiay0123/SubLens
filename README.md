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
- 媒体目录旁提供 **“目录树”**：按层级展开 NAS / 本机子目录并选中目录后直接扫描
- 查看视频的音频/字幕轨，自动标注文本字幕和图形字幕，并推荐最佳轨道
- 可手动指定字幕轨/音轨，或保持自动选择
- 选择识别模式、Whisper 模型、目标语言、并发数
- 启动/排队/取消翻译任务，实时查看阶段、进度和日志
- 左侧影片列表按番剧分组折叠（`番名/Season N` 自动合并到同一部番）；整组勾选即可一键加入批量翻译
- **整部番剧批量翻译**：一键加入队列并按集数顺序逐集执行
- 整批进度与每集状态、取消整批、失败集一键重试；刷新页面后可恢复查看仍在运行的批量任务
- **只封装字幕（不翻译）**：自动匹配同目录外挂字幕，一键封装进新 MKV；不翻译、不重新编码
- 直接下载生成的 SRT，或打开视频所在目录
- 同一时间只跑一集（单 worker 串行），避免多个 Whisper/ffmpeg 同时抢 GPU 和磁盘

常用参数：

```powershell
python -m sublens web --port 8765
python -m sublens web --root "\\NAS\media\links\电影" --root "D:\Movies"
python -m sublens web --host 0.0.0.0   # 允许局域网访问，注意安全
```

默认只监听 `127.0.0.1`，不需要登录，适合本机使用。

### 按目录树选择媒体目录

- 点击路径输入框旁的 **“目录树”**：以当前媒体目录为根，箭头逐层展开子目录（懒加载），点目录名选中。
- 顶部“常用位置”可快速切换当前目录、服务允许的媒体根目录和本机磁盘；“上一级”返回上级，“当前目录”回到打开目录树时的位置。
- 选中目录后点 **“选择此目录并扫描”**，路径会写回媒体目录输入框并立即扫描该层级。
- 只想扫一部番时，可以直接选到 `...\动漫\日本番剧\驱魔少年 (2006)` 这一层，比扫描整个 `links` 更快也更清晰。

### 整部番剧批量翻译（网页版）

1. 扫描包含这部番的媒体目录（可以用目录树选到整部番的文件夹，也可以填更大的媒体根目录）。
2. 左侧列表会把同一部番按分组折叠显示（例如 `镇魂街 (2016)` 下的 `Season 1`～`Season 5` 会归到同一组，标题显示“5 季 · 79 集”）。点击番剧标题行可展开/折叠；**勾选分组左侧的全选框**即可一次选中整部番加入批量翻译。
3. 也可以展开后逐集勾选；搜索时匹配的分组会自动展开，顶部“全选当前”会选中当前筛选结果。
4. 点击 **“批量翻译 (N)”**，确认识别模式、翻译引擎等设置后点击 **“开始批量翻译”**。

批量任务的行为：

- 按文件名自然排序（`E01 → E02 → E10`），由单个 worker **逐集串行执行**，不会同时启动多个 ffmpeg/Whisper。
- 每集**自动选择字幕轨/音轨**；批量设置里的单集轨道索引不生效。若某集需要指定轨道，请单独选中该集翻译。
- 已有 `*.zh.srt` 的集默认自动跳过；勾选“覆盖已有结果”或单集加 `--force` 可重做。翻译缓存仍会复用。
- 面板显示整批进度、成功/失败/跳过数量以及每集状态；可随时 **取消整批**，失败集可在整批结束后 **一键重试**。
- 可以关闭批量视图回单集页面（顶部“批量任务”按钮可返回）；刷新页面会自动恢复正在运行的批量任务。
- 批量任务记录保存在服务进程内存中，**重启网页服务后会丢失**（已生成的字幕不受影响）。
- 仅支持网页版操作；CLI 的 `run` 仍然一次处理一个视频，可用循环脚本批量执行。

### 只封装字幕（不翻译）

适用于视频本身只有画面和音轨、字幕是另一个文件的场景（例如投屏/电视播放）：

1. 在左侧点选视频。页面“**只封装字幕（不翻译）**”卡片会自动扫描视频同目录下的 `.srt` / `.ass` / `.ssa` / `.vtt` 文件，与视频同名的排在最前并自动选中；也可以从下拉列表选择同目录其它字幕。
2. 点击 **“只封装字幕（不翻译）”**，生成 `<视频名>.mux.mkv`（新文件，原视频不动，`.zh.mkv` 翻译输出不受影响）。不需要翻译或联网。
3. 若同名输出已存在，勾选“覆盖已有封装文件”再点一次。

画质相关：

- 封装使用 ffmpeg `-c copy` 流复制，**不重新编码**；分辨率、码率、HDR、声道、音轨和原有字幕轨都保持不变，不会变模糊。
- 只是增加一条字幕轨（原字幕轨保留，新轨设为默认），文件体积会增加一条字幕和 MKV 容器的少量开销。
- `.ass` / `.ssa` 在 MKV 中保留 ASS 样式和特效；`.srt` / `.vtt` 转为 Matroska 文本字幕。播放器需要能渲染 MKV 内嵌字幕。
- 原视频全程只读，不会被改写。

## 谷歌官方 Cloud Translation API（遇到 429 / Sorry 时推荐）

免费 Web 接口（`translate.googleapis.com`）被 Google 限流或要求人机验证时，页面/任务会提示 **HTTP 429 / Sorry 页面**。这是出口 IP 的风控，不是断网；换节点或等待有时能恢复，但想稳定使用谷歌翻译，建议改用官方 Cloud Translation API（v2）：

1. 在 Google Cloud Console 创建项目，开通 **Cloud Translation API**（可能需要启用结算账号；免费额度与计费以控制台为准）。
2. 在 **APIs & Services → Credentials** 创建 API Key，建议把该 Key 限制为只能调用 Cloud Translation API。
3. 网页版把“翻译引擎”切到 **“谷歌翻译（官方 Cloud API）”**，粘贴 API Key；需要代理时同时填写代理。单个影片和批量翻译都支持该引擎。
4. 命令行也可以：

   ```powershell
   python -m sublens run "D:\Movies\movie.mkv" --provider google-cloud --google-api-key "你的API Key" --proxy http://127.0.0.1:7897
   ```

说明：网页不会把 API Key 写入浏览器 `localStorage`，任务列表 API 中会显示为 `***`；网页启动的翻译子进程通过环境变量 `GOOGLE_API_KEY` 读取它。官方 API 与免费 Web 接口共用翻译缓存目录，但缓存按 provider 分开。

## 百度通用文本翻译 API

网页版把“翻译引擎”切到 **“百度翻译（通用文本翻译 API）”**，填开放平台 **AppID** 和 **密钥**（不要填到聊天/脚本里）；命令行用：

```powershell
python -m sublens run "D:\Movies\movie.mkv" --provider baidu --baidu-app-id "你的APPID" --baidu-secret-key "你的密钥" --workers 1
```

- 百度按**源语言字符数**计费：汉字、字母、标点、空格、换行都计入；单次请求会动态切到 ≤2000 字符且 ≤6000 字节（以百度文档为准）。
- **每月字符上限**是必填的本地保护：默认 `1000000`（可在网页输入框修改，范围 1–1000000）。每次真正发送 HTTP 请求前，先在 `cache\baidu_quota.sqlite3` 中原子预占请求 `q` 的字符数；达到上限会直接停止、**不会把请求发给百度**。请求失败也不退回预占，宁可提前停译也不超额度。自然月切换后自动从 0 重新计数。
- 账本只记录 **SubLens 自己发出的请求**。如果这个 AppID 本月在别处也调用过百度翻译，请把“百度每月字符上限”改成“100 万 − 已用字符数”，或者换一个新 AppID；否则账本会从 0 算起，可能超过百度的真实剩余额度。
- 百度接口对免费/认证版的 QPS 有限制（文档：标准版 QPS=1，个人认证高级版 QPS=10）；SubLens 对百度固定单并发并间隔 ≥1.05 秒，不需要调大 `--workers`。

## 本地模型翻译（Qwen 等）

除了谷歌翻译，SubLens 现在支持 **OpenAI 兼容的本地模型**（LM Studio、llama.cpp server、Ollama、vLLM）。
网页版把“翻译引擎”切到“本地模型（OpenAI 兼容）”，填模型 id、服务地址和批量即可；
命令行使用 `--provider local --local-url http://127.0.0.1:1234/v1 --local-model "<id>"`。

网页顶栏的“本地模型”状态旁有 **“启动模型 / 关闭模型”** 按钮，点击即可调用本机的 `start-model.ps1` / `stop-model.ps1`。按钮会显示启动中/关闭中并自动刷新在线状态；有任务正在运行或排队时会禁用，避免抢显存或中断翻译。模型关闭时，使用 Google 或百度翻译的任务仍可正常运行。

详细步骤、Qwen4-35B-A3B 在 24GB 显存上的加载参数和效果优化见 [docs/local-qwen.md](docs/local-qwen.md)。

### 按语言自动选用本地模型

网页版“翻译引擎”里还有 **“本地模型 · 自动按语言”**，命令行对应
`--provider local-auto`。它会在拿到源字幕或 ASR 文本后自动检测语言，再选择模型：

- 英语 → **Qwen3.8-27B**（`Qwen3.8-27B-UD-Q4_K_M.gguf`，15.4GB）
- 日语及其他语言 → **Hy-MT3-30B-A3B**（`Hy-MT3-30B-A3B-Q4_K_M.gguf`，18.2GB；多语种兜底）

判断顺序是：字幕轨/音轨语言标签 → 文本特征（假名、拉丁字母等）→ 无法判断时回退 Hy-MT3。
24GB 显存放不下两个大模型，因此每个任务开始前会自动关闭旧模型、启动目标模型并等待就绪；
首次加载或切换通常多花约 10–25 秒。该功能默认使用 `F:\AI\models\` 下的两个模型文件，
缺少 Qwen 模型时自动退回 Hy-MT3。

### DeepSeek V4.1 Flash（本机 DSH 网关）

如果本机 DSH / Magpie 正在运行，网页版还可以直接选择 **“DeepSeek V4.1 Flash（本机 DSH 网关）”**，
命令行对应 `--provider deepseek`。默认地址为 `http://127.0.0.1:3425/v1`，模型为
`opencode-go/deepseek-v4.1-flash`，可分别通过环境变量 `SUBLENS_DEEPSEEK_URL`、
`SUBLENS_DEEPSEEK_MODEL` 覆盖。

- SubLens 只是现有网关的普通 HTTP 客户端，**不修改网关配置、不添加模型、不重启网关**
- 翻译时只在单次请求体里发送 `reasoning_effort: "none"` 关闭思考，不影响其他调用方
- 不占本机显卡；需要 DSH / Magpie 正在运行，并会使用该网关的额度
- 网关不可用时该后端会报连接错误，不会尝试启动或修改 Magpie

## 自动复用已有中文字幕

网页版的单集与批量设置里默认勾选 **“已有中文字幕优先”**（命令行对应 `--reuse-existing-subs`）。开启且未勾选“覆盖已有结果”时，每集按以下顺序处理：

1. 已有内嵌中文轨道（流语言 `zh/chi/zho` 或标题含“中文/简/繁”等）→ 直接跳过，不翻译、不改文件。
2. 没有内嵌中文，但同目录有同名外挂中文字幕（例如 `*.zh.srt`、`*.zh-CN.srt`、`*.chi.zh-cn.ass`、`*.chinese(简英).default.ass`）→ 把最合适的一条**原地封装**为新的默认中文字幕轨，视频/音频流直接复制；外挂字幕保留，不生成第二个视频文件。
3. 内嵌中文和外挂中文都没有 → 才进入原来的翻译流程。

外挂候选只接受同 stem 的字幕文件，并会读字幕内容确认是中文，排除纯英文/日文、forced、评论/听障优先降权；简体中文优先于繁体，纯中文优先于中英双语。`--force`（覆盖已有结果）时此优先逻辑不生效，按原流程重新翻译。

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
| `--provider google\|google-cloud\|baidu\|local\|local-auto\|deepseek` | 免费 Web 接口 / 谷歌官方 API / 百度通用文本翻译 / 本地模型 / 按语言自动选本地模型 / 本机 DSH 网关 DeepSeek |
| `--google-api-key` | 官方 API Key，也可用环境变量 `GOOGLE_API_KEY` |
| `--baidu-app-id` / `--baidu-secret-key` / `--baidu-monthly-limit` | 百度开放平台凭据、每月字符上限（默认 1000000） |
| `--bilingual` | 额外输出中英双语 SRT |
| `--mux` | 把字幕封装进 `<视频名>.zh.mkv` |
| `--reuse-existing-subs` | 已有内嵌中文跳过；只有外挂中文则原地封装；都没有才翻译（`--force` 时不生效） |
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
    ├── baidu_quota.sqlite3    # 百度翻译每月字符额度账本
    └── jobs\                 # 每部影片的源字幕 / 音频中间文件
```

## 常见问题

**Q：提示 429 / Sorry 页面 / 翻译很慢？**
这是 Google 免费 Web 接口的限流或反爬（Google 返回 `429 Too Many Requests` 或 `.../sorry/index?...` 人机验证页），不是 SubLens 的代理没开。可以尝试切换代理节点、把 `--workers` 调小（如 1–2）或稍后重试；如果出口 IP 持续被限制，改用官方 Cloud Translation API 或本地模型更稳定。界面把这种情况显示为“谷歌免费翻译接口触发了限流或人机验证（HTTP 429 / Sorry 页面）”。已成功的翻译会缓存，重跑可跳过。

**Q：任务卡在“提取字幕 100%”，后面没有日志？**
这是旧版本在谷歌连接超时时静默重试导致的现象。现在翻译前会做一次 6 秒连通检查，连不上会立即在日志里报“无法连接谷歌翻译”，不会空转。国内网络通常需要代理/VPN：
- 网页版在“代理”里填 `http://127.0.0.1:7890`（Clash 默认端口）
- 命令行加 `--proxy http://127.0.0.1:7890`
- 或设置环境变量 `HTTPS_PROXY`

注意：Windows 的“系统代理”设置不会自动传递给 Python。使用 Clash 等系统代理时，请把网页里的“代理”框填成实际端口（例如 `http://127.0.0.1:7897`）；如果网页已填代理仍被拒绝，先确认节点能打开谷歌翻译。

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
