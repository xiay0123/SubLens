# 用本地模型做字幕翻译

> 2026-12-29 更新（RTX 4090 24GB）：优先试用 **Hy-MT3-30B-A3B** 的 `Hy-MT3-30B-A3B-Q4_K_M.gguf`（18.16 GiB，翻译专用、支持日语、非思考，约 3B 激活），或 **Qwen3.8-27B** 的 `Q4_K_M`（15.43 GiB，更通用，需关闭 thinking）。
> 下文第 1 节是早先按 Qwen4-35B-A3B 估算的配置；实测 Unsloth 的 Qwen4-35B-A3B GGUF 的 `UD-Q4_K_M` 两片合计约 32.8 GiB，24GB 显存装不下整份 Q4_K_M，不要按旧估算直接加载。

SubLens 已支持 **OpenAI 兼容** 的本地模型：LM Studio、llama.cpp server、Ollama、vLLM 都可以。
模型具体仓库名/量化文件名以你下载页面的为准；程序只认服务端 `/v1/models` 返回的模型 id。

## 1. 24GB 显存的最佳加载配置

目标设备：RTX 4090 24GB、32GB 内存。

35B 总参数、A3B 激活的 MoE 模型，4-bit 权重约 20GB，给 KV Cache 的余量不多，推荐：

| 设置 | 推荐值 |
|---|---|
| 量化 | **Q4_K_M** 优先；显存不够用 Q3_K_M / IQ4_XS |
| 上下文长度 | **8192**；不够就降到 4096 |
| GPU offload | 尽量全部层；OOM 就少 offload 几层，或把部分 MoE 层放 CPU |
| 并发 | **1**（SubLens 本地模式自动单并发） |
| 批量 | 每批 **8–12 条** 字幕，默认 10 |
| 温度 | 0.2（SubLens 已内置） |
| Thinking/推理模式 | **关闭**（如果有这个开关；只输出最终译文 JSON） |
| 显存清理 | 翻译时关掉占显存的游戏/浏览器硬件加速 |

判断标准：LM Studio 预计显存占用最好不超过约 **22GB**；如果接近 24GB，先降上下文到 4K，
再减少 batch，仍不够就降低量化或部分 offload 到 CPU。

## 2. 启动本地服务

### LM Studio（最省事）

1. 安装 LM Studio，把模型下载到 `E:\repository\SubLens\models\...`（或 LM Studio 自己的模型目录）。
2. 加载 Qwen4-35B-A3B 的 GGUF，设置上下文 8192、GPU offload 最大、Thinking 关闭。
3. 开发者 / Developer 页签 → Start Server，端口默认 `1234`。
4. 浏览器打开 `http://127.0.0.1:1234/v1/models`，确认能看到模型 id。

SubLens 里填：

```text
翻译引擎   本地模型（OpenAI 兼容）
本地模型名  <上一步 /v1/models 返回的 id>
本地服务地址 http://127.0.0.1:1234/v1
本地批量    10
翻译并发    1（自动）
```

### llama.cpp server

```powershell
E:\repository\SubLens\tools\llama-server.exe ^
  -m E:\repository\SubLens\models\qwen4-35b-a3b\你的量化文件.Q4_K_M.gguf ^
  --host 127.0.0.1 --port 1234 --ctx-size 8192 --n-gpu-layers 999 --flash-attn
```

不同版本的 llama.cpp 参数名可能略有差异（例如 MoE offload / reasoning 相关开关），
以 `llama-server --help` 为准。启动后同样访问 `http://127.0.0.1:1234/v1/models`。

### Ollama

```powershell
ollama serve
ollama list          # 看实际模型名
```

OpenAI 兼容地址：`http://127.0.0.1:11434/v1`，模型名填 `ollama list` 里显示的 id。

## 3. 在 SubLens 里调用

### 网页版

`http://127.0.0.1:8765/` → 选片 → 翻译引擎选“本地模型（OpenAI 兼容）” →
填模型名/地址 → 开始翻译。页面会实时显示阶段、进度和日志。

### 命令行

```powershell
cd E:\Code\电影字幕翻译\SubLens

# 只翻译已有 SRT
python -m sublens translate "movie.en.srt" -o "movie.zh.srt" ^
  --provider local ^
  --local-url http://127.0.0.1:1234/v1 ^
  --local-model "<模型 id>" ^
  --local-batch 10 ^
  --bilingual

# 视频完整流程：字幕提取/Whisper + 本地模型翻译
python -m sublens run "D:\Movies\movie.mkv" ^
  --provider local ^
  --local-url http://127.0.0.1:1234/v1 ^
  --local-model "<模型 id>" ^
  --local-batch 10 --bilingual
```

可选环境变量：`SUBLENS_LOCAL_URL`、`SUBLENS_LOCAL_MODEL`、`SUBLENS_LOCAL_API_KEY`。

## 4. SubLens 的本地翻译协议

- 把连续的 8–12 条字幕作为一个 JSON 数组发给模型；
- 要求返回等长 JSON 字符串数组；
- 条数不符/保留英文原文/非法 JSON：自动对半拆批重试，单条仍失败则保留原文；
- 译文按 `local:<模型名>` 写入 SQLite 缓存，不同本地模型不会混用；
- 默认单并发，避免多次请求同时挤爆显存。

## 5. 想达到最好的效果

1. **源字幕选干净的对白轨**：不要选 SDH/CC（带音效描述）的轨，网页里手动选普通英语字幕轨。
2. **上下文 8K、批量 10 条** 是 24GB 上的平衡点；OOM 就降 4K / 批量 6–8。
3. **关闭 Thinking**：让模型直接给 JSON 译文，否则可能把 token 花在思考过程中。
4. 每批译文经过条数/原文校验，拆批重试会慢一些但不会把错位字幕写进 SRT。
5. 专有名词和角色名建议抽查；可以在 `sublens/translate.py` 的 `SYSTEM_PROMPT` 里加术语表提示。
6. 整片翻译建议单独跑，不要同时运行大型游戏或另一份 Whisper 任务。

## 常见问题

- `无法连接本地模型服务`：确认 LM Studio / llama.cpp 已点 Start Server，地址以 `/v1` 结尾。
- `模型列表中未找到`：`--local-model` 要和 `/v1/models` 返回的 id 完全一致。
- 超时 / 显存不足：降低上下文和批量、降低量化、减少 GPU offload，或关闭 Thinking。
- 想重新翻译：网页勾选“覆盖已有结果”，或命令行加 `--force`；已翻译成功的条目仍走缓存。
