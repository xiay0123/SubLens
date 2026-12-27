from pathlib import Path
from html import escape

OUT = Path(__file__).resolve().parent
parts = []
def add(s): parts.append(s)
def text(x,y,s,size=17,color='#475569',weight=400):
    add(f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" font-weight="{weight}">{escape(s)}</text>')
def box(x,y,w,h,title,lines=(),tag=None,color='#5368df',fill='#ffffff'):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="16" fill="{fill}" stroke="#dbe3ef"/>')
    add(f'<rect x="{x}" y="{y+20}" width="4" height="26" rx="2" fill="{color}"/>')
    text(x+20,y+34,title,21,'#172b4d',650)
    for i,s in enumerate(lines): text(x+20,y+59+i*21,s,16)
    if tag: text(x+20,y+h-14,tag,14,color,550)
def arrow(d,dashed=False,color='#8493ac'):
    add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="2" {"stroke-dasharray=\"6 5\"" if dashed else ""} marker-end="url(#arrow)"/>')
add('''<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="1370" viewBox="0 0 1600 1370"><defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0L10 5L0 10Z" fill="#8493ac"/></marker></defs><style>text{font-family:'Microsoft YaHei','Segoe UI',sans-serif}</style><rect width="1600" height="1370" fill="#f5f7fc"/>''')
text(60,61,'SubLens · 项目架构图',34,'#152a48',750)
text(60,95,'本地 Python 应用 ｜ 网页与 CLI 共用处理流水线 ｜ 根据当前源码绘制',18)
text(1210,60,'ARCHITECTURE / 01',15,'#5368df',650)
text(1210,91,'实线：调用 / 数据   虚线：状态回传',14)

box(60,135,335,145,'浏览器 · 网页界面',['扫描媒体库、选片、选轨、代理设置','启动 / 取消任务，下载字幕'], 'web/static · HTML / CSS / JavaScript')
box(480,135,625,145,'HTTP 服务 · 控制进程',['ThreadingHTTPServer · 默认 127.0.0.1:8765','MovieScanner + REST API + JobManager'], 'web/server.py · web.bat → cli.py web')
box(1190,135,350,145,'命令行入口',['拖拽单个视频 / 直接执行命令','run / translate / probe / mux / doctor'],'run.bat → __main__.py → cli.py')
arrow('M395 183H480'); text(400,167,'HTTP',13)
arrow('M480 247H395',True); text(399,269,'约 0.9s 轮询',12)

add('<rect x="390" y="325" width="715" height="835" rx="22" fill="#edf1ff" stroke="#c8d2fa"/>')
text(415,361,'执行层 · 单个翻译任务',23,'#3446a5',650)
text(415,389,'网页：单 worker 排队 → Python 子进程；CLI：直接运行同一流水线',15)
box(425,420,645,115,'流程编排与媒体探测',['pipeline.py · 参数校验、选轨、auto / subs / asr 分流','media.py + PyAV · 读取容器、语言、声道、字幕类型'],color='#5368df')
arrow('M790 280V303H1078V404H790V420'); text(595,302,'队列调度 / 子进程',14)
arrow('M1365 280V308H1090V402H1020V420');
text(1170,330,'直接调用（不经过网页队列）',14)

box(60,420,270,130,'视频源',['NAS / 本地文件系统','MKV、MP4 等容器'],'原视频只读，不上传整部影片',color='#0d9488')
arrow('M330 478H425'); text(342,461,'读取',14)
box(425,585,300,115,'路径 A · 内嵌文本字幕',['media.py → FFmpeg','提取 / 转换为源 SRT'], '有可用文本字幕时优先',color='#0d9488')
box(770,585,300,115,'路径 B · 音轨识别',['FFmpeg → 16kHz 单声道 WAV','asr.py → faster-whisper'], '无文本字幕 / 强制 ASR',color='#5368df')
arrow('M745 535V557H575V585'); arrow('M745 557H920V585')
text(491,575,'subs',13,'#0d9488'); text(940,575,'asr',13,'#5368df')
box(1190,570,350,145,'本地推理与模型',['faster-whisper / CTranslate2','CUDA 优先，失败回退 CPU','Hugging Face：首次下载模型'],'模型落盘 models/，识别在本机',color='#5368df')
arrow('M1070 638H1190'); text(1109,624,'推理',14)

box(425,745,645,90,'源字幕统一模型 · Cue(start, end, lines)',['srt.py · SRT 解析 / ASR 分段合并 / 时间轴处理'],color='#0d9488')
arrow('M575 700V722H745V745'); arrow('M920 700V722H745')
box(425,880,645,115,'翻译层 · translate.py',['GoogleWebTranslator / GoogleCloudTranslator（CLI 可选）','缓存查询 → 批量并发请求 → 重试 / 限流 / 连通检查'],'免费接口支持代理；官方 Cloud API 需要 Key',color='#b07822')
arrow('M745 835V880')
box(1190,865,350,145,'外部翻译服务',['Google Translate Web endpoint','Google Cloud Translation v2','只发送待翻译文本'],'requests · HTTPS / 可选代理',color='#b07822')
arrow('M1070 925H1190'); arrow('M1190 967H1070'); text(1101,908,'文本',14); text(1101,990,'译文',14)
box(60,865,270,145,'翻译缓存 · SQLite',['TranslationCache','按后端 / 语言 / 原文复用','命中缓存时不请求网络'],'cache/translations.sqlite3',color='#b07822')
arrow('M425 925H330'); arrow('M330 967H425')
box(425,1040,645,90,'排版与输出',['srt.py · 中文换行 / 标点 / 双语排版 → 写入 SRT'],color='#0d9488')
arrow('M745 995V1040')

box(60,600,270,160,'任务状态与运行日志',['stdout / stderr 合并读取','解析 tqdm 阶段 / 百分比','Job 存在服务内存中'],'服务重启后任务记录不保留',color='#5368df')
arrow('M425 1067H360V685H330',True)
arrow('M196 600V575H350V310H515V280',True)
text(60,800,'不是 WebSocket：浏览器定时轮询',13,'#64748b')
text(60,823,'不是持久任务库：SQLite 只存译文',13,'#64748b')

box(1190,1040,350,120,'可选封装 · FFmpeg',['media.py · mux_subtitle()','复制音视频流 + 新增字幕轨'],'生成新的 .zh.mkv，不重编码',color='#0d9488')
arrow('M1070 1085H1190'); text(1105,1070,'--mux',14)

box(60,1210,530,115,'运行资源 · E:\\repository\\SubLens',['tools/ffmpeg.exe · models/Whisper 模型','cache/jobs/ 中间 WAV、源字幕；成功后通常清理'],'config.py · SUBLENS_HOME 等环境变量配置',color='#5368df')
box(650,1210,890,115,'最终产物 · 默认写入视频同目录',['中文 .zh.srt  /  双语 .zh-en.srt  /  可选 .zh.mkv','可用 --out 指定目录；视频目录不可写时回退到项目 output/'],'网页通过 /api/download 下载字幕；原视频保持不变',color='#0d9488')
arrow('M745 1130V1210'); arrow('M1365 1160V1210')
text(62,1352,'说明：图中展示现有实现，不包含未实现的云任务系统、数据库队列或字幕 OCR。',14)
add('</svg>')
svg=''.join(parts)
(OUT/'architecture.svg').write_text(svg,encoding='utf-8')
html='''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>SubLens 架构总览</title><style>*{box-sizing:border-box}body{margin:0;background:#f5f7fc}svg{display:block;width:100%;height:auto;min-width:1000px}main{overflow:auto} @media print{svg{min-width:0}@page{size:landscape;margin:0}}</style></head><body><main>'''+svg+'''</main></body></html>'''
(OUT/'architecture.html').write_text(html,encoding='utf-8')
print('Created architecture.svg and architecture.html')
