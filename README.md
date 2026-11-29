# 网页视频字幕采集器（VideoSubCapture）

实时采集**系统扬声器**输出的声音（浏览器里播放的抖音 / B站视频语音），
经能量 VAD 自动分句后送 **小米 MiMo ASR（mimo-v2.5-asr）** 实时转写为中文字幕，
导出前可选 **AI 精校**（合并断句 → 整段精转 → 大模型校对）提升最终文字准确率，
支持导出 **TXT / DOCX / SRT**。

## 安装

双击 `dist\VideoSubCapture-Setup.exe` → 下一步 → 安装（中文向导，免管理员权限，
安装到 `%LOCALAPPDATA%\Programs\VideoSubCapture`，含开始菜单与桌面快捷方式、卸载入口）。

> 依赖系统已安装 **Microsoft Edge WebView2 运行时**（Win10/11 一般自带；安装器会自动检测并提示）。

## 使用

1. 打开软件，「采集设备」保持默认（★ 标记为系统默认扬声器）；
2. 点击 **▶ 开始采集**；
3. 在浏览器播放抖音 / B站视频（先点开始，再播视频）；
4. 右侧实时出现中文字幕（转写中的行带光标闪烁，可直接点击文字修改错别字）；
5. 点 **停止** 后，用 **TXT / DOCX / SRT** 按钮导出；
   - TXT：utf-8-sig 编码（记事本直接可读），含元信息与时间戳
   - DOCX：标题 + 元信息 + 每条「时间戳 + 正文」排版
   - SRT：标准字幕格式，可挂到播放器

### AI 精校（v1.1，默认开启）

实时字幕追求速度，**导出文字追求准确**——导出时可勾选「AI 精校」，走三级管线：

1. **合并断句**：把 8 秒强制切分切碎的相邻片段合并回自然段落（解决句子被切断）
2. **整段精转**：拼接段内原始音频（采集时已缓存到 `audio_cache\`），
   带上一段上下文 prompt 整段重新转写，`temperature=0`——比逐小段流式识别率更高
3. **AI 校对**：`mimo-v2.6-pro` 修正同音字错别字（的/地/得、做/作）、
   补全标点、按语义断句；按字符比例把合并段时间回分配到每句

任何一级失败自动降级（精转跑偏检测、行数/字数校验、LLM 失败回退原文），
**保证导出结果不劣于实时字幕**。精校期间导出按钮下方显示进度
（合并断句 → 整段精转 → AI 校对 → 切分时间轴）。

### 界面与操控（v1.2）

- **昼夜模式**：顶栏「🌙 夜间 / ☀ 白天」一键切换，亮/暗两套配色，悬浮小窗同步跟随；
- **字号调节**：顶栏「A− 17 A＋」实时调节字幕正文字号（11–40px），改动立即生效并持久化；
- **悬浮控制小窗**：主窗口最小化时自动弹出（也可点顶栏「⧉ 悬浮窗」手动开关），
  无边框置顶小窗常驻屏幕右下角，随时 **▶ 开始 / ⏸ 暂停 / ■ 停止**，
  带状态灯、计时、字幕数、音量电平与最近一句字幕；点 × 只隐藏不退出，
  点 ▢ 一键返回主界面。

### 控制说明

| 按钮 | 作用 |
|---|---|
| ▶ 开始采集 | 启动回环采集 + 转写 |
| ⏸ 暂停 / ▶ 继续 | 暂停期间不计时间轴，未转写的尾句会自动结算 |
| ■ 停止 | 结束采集，字幕自动保存到本地会话（下次打开自动恢复） |
| 🗑 清空 | 清空全部字幕（连点两次确认） |
| 灵敏度 | 设置里调节，语音被漏切时调高，噪音误触发时调低 |
| 单段最长 | 一句话的最大时长（默认 8 秒），带 BGM 的视频按此节奏分块 |

## 配置（API Key）

首次启动会自动从 `C:\Users\<你>\.workbuddy\models.json` 读取 **小米 MiMo 网关地址与 API Key**
（id 含 xiaomimimo 的条目）；也可在左侧「设置」中手动填写：

- 接口地址：`https://token-plan-cn.xiaomimimo.com/v1`
- 识别模型：`mimo-v2.5-asr`（官方 ASR 模型，中英双语 + 方言 + 歌词）
- 语言：zh / en / auto

设置保存在 `%LOCALAPPDATA%\VideoSubCapture\config.json`。

## 技术要点

- **采集**：WASAPI loopback（soundcard），48kHz 单声道，100ms 分块，暂停时丢帧不推时间轴
- **分句**：自适应噪声底的能量 VAD + 0.6s 尾静音判定 + 0.2s 前瞻 + 8s 强制切分
- **转写**：`POST {base}/chat/completions`，`input_audio` base64 消息格式，
  流式 SSE 增量出字（首字约 0.3s），失败自动降级非流式
- **速率**：ASR 约 0.5~1s / 段，RPM 上限 100 远未触及

## 目录结构与二次构建

```
video-sub-capture/
├── main.py            # 入口：Backend（采集/分句/转写/导出编排）+ pywebview GUI + 自测
├── core/
│   ├── config.py      # 配置与会话持久化（含 models.json 自动导入）
│   ├── capture.py     # WASAPI loopback 采集线程
│   ├── segmenter.py   # 能量 VAD 分段器
│   ├── asr.py         # MiMo ASR 客户端（流式/非流式、上下文 prompt、重采样、WAV 封装）
│   ├── polish.py      # 导出精校管线（合并断句/整段精转/LLM 校对/时间回分配）
│   └── export.py      # TXT / DOCX / SRT 导出
├── ui/                # index.html / app.css / app.js（昼夜双主题）+ mini.html（悬浮控制小窗）
├── build/
│   ├── subcapture.spec  # PyInstaller 规格（onedir、无控制台、图标）
│   ├── setup.iss        # Inno Setup 脚本（中文向导、免管理员）
│   ├── ChineseSimplified.isl  # Inno 中文语言包（UTF-8 BOM）
│   └── build.py         # 一键构建
└── dist/
    ├── VideoSubCapture/           # 绿色便携版（可直接运行 exe）
    └── VideoSubCapture-Setup.exe  # 安装包
```

重新构建：

```bash
python build/build.py
# = PyInstaller(临时目录) → 同步 dist/VideoSubCapture → ISCC 生成 Setup.exe
```

开发自测：

```bash
python main.py --test-pipeline   # 无界面端到端（采集→转写→校验）
python main.py --selftest        # 带界面端到端 + 自动截图
```

## 注意事项

- 采集的是**整个系统**的声音：视频之外的声音（微信提示音、音乐）也会被转写；
  请保持只有目标视频在播放。
- 抖音 / B站请用**网页版浏览器**播放（软件采集的是浏览器输出的声音，与网站无关）。
- 字幕会话保存在 `%LOCALAPPDATA%\VideoSubCapture\session.json`，
  关闭软件后再次打开会自动恢复；「清空」可重置（同时清理音频缓存）。
- 精校用的段落音频缓存在 `%LOCALAPPDATA%\VideoSubCapture\audio_cache\`
  （约 32KB/秒语音），供导出时整段精转；「清空」字幕会一并删除。
- 精校模型默认 `mimo-v2.6-pro`（设置里可改），走同一个 MiMo 网关与 Key。
