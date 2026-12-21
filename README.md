# 最小 Agent Harness

这是一个用 Python 标准库实现的命令行 Agent。它能按需调用计算、离线搜索和待办工具，并用 SQLite 保存每个会话的对话历史、工具轨迹和待办。

## 运行方式

需要 Python 3.10 或更高版本。以下 PowerShell 命令都在项目根目录执行，无需安装第三方包。

### 离线演示

```powershell
$sid = python -m agent_harness new
python -m agent_harness ask $sid "你好"
python -m agent_harness ask $sid "计算 2+3*4"
python -m agent_harness ask $sid "再乘以 3"
python -m agent_harness ask $sid "查一下上海天气并记待办"
python -m agent_harness ask $sid "查看待办"
python -m agent_harness trace $sid
```

前两条计算应得到 `14` 和 `42`。天气工具返回固定样例，待办列表中应该多一条带伞提醒。用 `python -m agent_harness chat $sid` 进入交互模式，输入 `/exit` 退出。下次用同一个会话 ID 可以继续聊天。

`python -m agent_harness list` 列出当前用户的会话和已保存轮数。使用 `--verbose` 在执行时查看工具日志。默认用户标识是 `local`，数据库文件是启动目录下的 `agent.sqlite3`。如果使用 `--user` 或 `--db`，创建和继续会话时应指定相同的值。这些选项写在 `new`、`ask`、`chat` 等子命令之前。

### 使用真实模型

在项目根目录创建或编辑 `.env`，例如使用能够调用 `deepseek-flash` 的 DeepSeek 账户。

```dotenv
AGENT_API_BASE=https://api.deepseek.com
AGENT_MODEL=deepseek-flash
AGENT_API_KEY=填入自己的密钥
```

```powershell
$sid = python -m agent_harness new
python -m agent_harness --live ask $sid "计算 2+3*4"
python -m agent_harness --live chat $sid
```

`--live` 会读取项目根目录的 `.env`，同名环境变量优先。切换到 OpenAI 时，把地址改为 `https://api.openai.com/v1`，同时填写对应的模型名和密钥。提交代码时保留本地的 `.env` 和 SQLite 数据库。

## 系统设计

1. **读取会话。** `Agent.run()` 根据用户标识和会话 ID 读取 SQLite 中的历史，组装模型输入。
2. **调用模型。** 真实模型模式把工具名称、用途和参数 Schema 随请求一起发送，由模型选择直接回复或调用工具。离线演示用确定性规则产生相同格式的回复。
3. **执行工具。** 程序解析 `tool_calls`，校验工具名与参数。下面是工具和典型参数。

   | 工具 | 功能 | 参数示例 |
   | --- | --- | --- |
   | `calculator` | 计算支持的算术表达式 | `{"expression":"2+3*4"}` |
   | `search` | 查固定的天气、周报和 SQLite 样例 | `{"query":"上海天气"}` |
   | `todo` | 添加、完成或分页查看当前会话的待办 | `{"action":"add","title":"写周报"}` |

4. **回填并继续。** 每个工具结果用对应的 `tool_call_id` 回填，模型可以用结果继续调用工具。参数错误也作为工具结果回填。默认一条用户消息最多请求模型 6 次。
5. **保存。** 待办新增与完成在工具执行时按 `owner + session_id` 写入 `sessions.todos`。对话、旧消息摘录和工具轨迹在最终回复后写入 `turns`。后续模型请求失败时，已写入的待办仍可以查看。工具轨迹记录调用 ID、工具名、步骤、是否成功和耗时。

入口在 [`__main__.py`](agent_harness/__main__.py)，模型适配在 [`model.py`](agent_harness/model.py)，工具循环与上下文组装在 [`runtime.py`](agent_harness/runtime.py)，工具及数据存取见 [`tools.py`](agent_harness/tools.py) 和 [`store.py`](agent_harness/store.py)。

## Memory 的召回时机与放置方式

程序在本轮开始时按会话读取最多 120 轮历史。每次请求模型前，用**本轮用户问题**匹配旧摘录，再把不断新增的工具结果放进本轮消息。召回发生在程序组装请求时，无需等模型再发起检索。

模型消息从前到后这样放置。

| 顺序 | 放入的内容 |
| --- | --- |
| 1 | 系统提示 |
| 2 | 召回的旧摘录，放在一条标注「仅供参考」的 `assistant` 消息里 |
| 3 | 最多最近 4 轮完整对话，调用与对应工具结果成对保留 |
| 4 | 本轮用户输入和本轮已有的工具调用、工具结果 |

每轮完成后，程序从用户输入和最终回复中各截取最多 250 个 UTF-8 字节，保存成摘录。把近期原文拼进请求时，用 24,000 字节作为请求组装上限，为旧摘录留出空间。放不下的轮次转入摘录候选。系统会用中文双字和英文词等关键词匹配，取最多 5 条相关摘录，摘录正文最多 2,650 字节。

工具 Schema 和消息一起计入 27,000 个 UTF-8 字节的预算。摘录放不下就跳过。如果系统提示、工具定义和本轮消息本身就超出预算，程序会报错。完整历史保存在 SQLite 中。截取的片段可能遗漏原文细节，例如数字恰好落在截取范围外时，模型就无法从摘录找回它。

## 测试

从项目根目录运行。

```powershell
python -B -m unittest discover -s tests -v
```

共 27 项自动测试，使用临时 SQLite 数据库、离线演示或模拟模型响应。覆盖工具循环、双会话续聊、上下文压缩、待办落库、并发和错误处理。可查阅 [测试用例清单](tests/测试用例.md) 和 [AI Prompt 与问题解决记录](AI_PROMPT_AND_DEBUG.md)。

