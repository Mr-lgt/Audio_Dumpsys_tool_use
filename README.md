# AgentDemo：DeepSeek + MCP 音频状态分析助手

## 最小 MCP 结构

这个版本把原来 `main.py` 内部的本地函数调用改成了独立 MCP Server：

```text
main.py → host/（模型对话与工具编排）
    │
    ├─ initialize
    ├─ tools/list
    └─ tools/call
    │  JSON-RPC over stdio
    ▼
mcp_server.py（MCP Server）
    └─ run_local_tool -> adb dumpsys -> JSON
```

- `mcp_client.py`：最小 MCP Client/stdio Transport；
- `main.py` 是命令行入口，创建并关闭两个客户端，提交问题、展示答案和询问是否续跑。
- `host/llm_client.py` 读取项目根目录的配置并创建 DeepSeek 客户端。
- `host/tool_adapter.py` 将 MCP 的 `inputSchema` 映射为模型工具的 `parameters`。
- `host/agent.py` 使用 `host/prompt.py` 的提示词管理对话和预算。模型返回工具请求时，通过 MCP Client 执行，再按 `tool_call_id` 回填结果，直到模型作答或预算耗尽。
- `mcp_server.py` 处理 MCP 消息，通过 `tools.list_tools()` 和 `tools.run_local_tool()` 发现和执行工具。Server 只依赖 Python 标准库和本地模块，真机采集还需要 ADB，无需模型 SDK 或 API Key。
- `tools/registry.py` 将工具名称、描述和处理函数放在同一张白名单中。新增无参数只读工具时，在 `tools/` 实现处理函数并注册，重启 Server 后即可发现。
- `tools/audio_*.py` 实现四类查询，共用 `adb.py` 的采集和 10 秒缓存、`parsers.py` 的文本解析以及 `artifacts.py` 的日志保存。

这是教学用的 MCP 最小子集，不代替完整 SDK；它刻意展开 JSON-RPC，方便观察 Kotlin SDK
中的 `Client -> Transport -> Server` 分层。正式项目应使用官方 MCP SDK。

## 工具与三层音频 dump 的对应关系

| 工具 | 数据源（adb） | 所属进程 | 分析什么 |
|---|---|---|---|
| `get_audio_focus` | `dumpsys audio` | system_server (Java) | 焦点持有者/焦点栈 |
| `get_audio_streams` | `dumpsys media.audio_flinger` | audioserver (Native) | 音频流线程、track 数、underrun，每个线程带 `active` 标记 + `active_count` 汇总 |
| `get_audio_routes` | `dumpsys media.audio_policy` | audioserver (Native) | Audio Patches 路由、已打开 output 与客户端 |
| `get_audio_devices` | `dumpsys media.audio_policy` | audioserver (Native) | 可用输入/输出设备，每个设备带 `active` 标记（true=当前正在播放/录制） |

> 判断"现在从哪出声音"：`get_audio_devices` 里 `active=true` 的输出设备，或 `get_audio_routes` 的 patches sink。

模型根据问题自主决定调用哪个（或哪几个）工具；实测对"分析音频状态"类问题会串行调用全部工具再综合作答。

## 依赖

Python 依赖包括 `openai`（DeepSeek 兼容 OpenAI SDK 协议）和读取本地配置的 `python-dotenv`：

```powershell
pip install -r requirements.txt
```

本机环境是 Python 3.8 + MSYS2/mingw64，新版 `openai` 的 Rust 依赖（jiter）装不上，
所以 `requirements.txt` 固定为 `openai==1.30.0` + `pydantic==1.10.18` + `httpx==0.27.2`
（全部纯 Python，已在本机 `.venv` 验证可安装、可运行）。

> 若你使用标准 CPython 3.10+，直接 `pip install openai>=1.0` 即可，无需这些固定版本。

另需 PC 上有 `adb`（读真机焦点时用，Python 侧走标准库 subprocess，无需装包）。

## 运行

```powershell
# 1) 设备：开发者选项开启 USB 调试，adb devices 能列出设备
adb devices
# 2) 在项目根目录 .env 中填写 DEEPSEEK_API_KEY=你的实际密钥
# 若 .env 不存在，可复制 .env.example 为 .env 后填写
# 3) 运行（本机必须用 venv 里的 python）
& ".\.venv\bin\python.exe" main.py
```

`.env` 已加入 Git 忽略规则，不要提交实际密钥。环境变量 `DEEPSEEK_API_KEY` 仍可使用，非空时优先于 `.env`。程序始终读取 `main.py` 所在目录的 `.env`，不受启动目录影响。

> 注意：本机裸 `python` 是 MSYS2 的 Python 3.8，装的是旧版 openai，跑不了这份代码；
> 依赖已装在工作区 `.venv` 里，请用上面的 venv python 运行。

**关键前提**：只有**有 App 正在持有音频焦点**（比如正在放音乐）时，焦点栈里才会有数据；
车机待机/无播放时栈是空的，工具会如实返回"当前无持有者"，不会造假数据。

## 轮次预算与续跑（防死循环 / 预算耗尽处理）

主循环封装为 `run_agent(messages, llm_client, mcp_client, llm_tools, ...)`，
返回 `(回答, 终止原因, 完整历史)`：

- **事前**：system prompt 告知模型"最多 N 轮"，促其规划调用顺序；
- **事中**：预算耗尽时注入降级指令 + 不传 `tools`，模型只能文字收尾，
  且被要求**未核实内容标注"未验证"、禁止编造**；
- **事后**：终止原因区分 `natural`（自然收敛）/ `budget_exhausted`（预算截断）；
  截断时打"可能不完整"警告，可续跑：

```python
answer, reason, messages = run_agent(messages, llm_client, mcp_client, llm_tools)
if reason == "budget_exhausted":
    answer, reason, messages = run_agent(
        messages, llm_client, mcp_client, llm_tools, resume=True
    )  # 追加预算，历史复用
```

另有重复调用拦截（同工具+同参数最多 2 次）。复杂任务的根本解法：拆解问题、
利用一轮多工具并行调用（`tool_calls` 是列表）、精简工具返回字段。

## 常见问题

**`openai.APIConnectionError: Connection error.`**
- 原因：Windows 系统代理被开启且指向本地代理（如 `127.0.0.1:10808`，V2Ray/Xray），
  而代理软件没在运行。`openai` 底层 httpx 默认信任系统代理，去连死代理就报连接错误。
- 解决（二选一）：
  1. 代码已内置修复：客户端用 `httpx.Client(trust_env=False)` 强制直连（DeepSeek 国内可直连）；
  2. 或打开代理软件 / 在 Windows 设置里关闭"使用代理服务器"。
- 验证：请求能到服务器时会返回 `AuthenticationError 401`（key 错），而不是连接错误。

**`AuthenticationError 401`**：API Key 无效，检查 `DEEPSEEK_API_KEY`。

## 输出：结果如何呈现

运行后终端会依次打印（全在终端，纯文本，无图表）：

1. `[tool-call] get_audio_focus({...})` —— DeepSeek 决定调用 MCP 工具；
2. `[saved] logs\dumpsys_audio_<时间戳>.txt` 与 `logs\focus_result_<时间戳>.txt` —— 落盘提示；
3. `[tool-result] {...json...}` —— 本地抓到的焦点栈 JSON（含 current_holder / stack_size / stack）；
4. 最后一行是 DeepSeek 生成的自然语言结论，例如：
   `"当前持有音频焦点的是 com.xxx（媒体播放，GAIN_MEDIA）"`

## 抓取产物保存在哪

每次调用工具都会在工作区 `logs/` 目录下生成文件（带时间戳，不覆盖）：

| 文件 | 内容 |
|------|------|
| `logs/dumpsys_audio_*.txt` | `dumpsys audio` 原始输出（焦点工具） |
| `logs/audio_flinger_*.txt` / `audio_flinger_parsed_*.txt` | flinger 原始输出 / 解析后的线程 JSON |
| `logs/audio_policy_*.txt` / `audio_policy_parsed_*.txt` | policy 原始输出 / 解析后的路由、设备 JSON |
| `logs/focus_result_*.txt` | 焦点解析结果 |

注意：这是**PC 端**的落盘目录（`E:\Code\AgentDemo\tool use\logs\`），不是设备端；
demo 不往设备写文件。

## 关键点：模型并不知道谁持有焦点

MCP Server 通过 `tools/list` 发布的定义只是“说明书”；真正读取数据的是
Server 进程中的 `run_local_tool()`：

- 模型根据问题决定调用 `get_audio_focus`；
- Host 发送 MCP `tools/call`，Server 执行 `adb shell dumpsys audio`，解析 `MediaFocusControl` 下的
  `Audio Focus stack entries` 段，**栈顶第一条即当前持有者**（含包名 / gain 类型 / usage）；
- 结果以 `role:"tool"` 消息回传，模型据此生成自然语言回答。

> App 层没有公开 API 查询全局焦点栈（AudioManager 只有 request/abandon 和自身 listener），
> 只有系统视角（system_server 的 mFocusStack）能看到，所以外部查询的标准入口就是 dumpsys.
