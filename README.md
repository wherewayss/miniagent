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

这里的一轮是一次完整的用户请求。它可以包含多次模型请求、多个工具调用和最终回复。SQLite 保存每个已完成轮次的原文和短摘录，Harness 在每次请求模型前挑选本次需要带上的历史。

### 什么时候读历史

1. 收到新用户消息后，`Store.snapshot()` 用当前用户和会话 ID 从 SQLite 读取一份快照，最多取最近 120 个已保存的轮次。最近 4 轮会读取完整消息和摘录，其余轮次只读取摘录供这次选择。
2. 第一次请求模型前，`assemble()` 从最新一轮往前尝试放入历史原文。每次按完整轮次加入，保留助手的工具调用和与之对应的全部工具结果。加入下一轮会超出近期历史的预算时，就从这一轮开始使用摘录。
3. 模型发起工具调用后，Harness 把调用及结果追加到本轮消息，然后重新组装下一次模型请求。这次仍使用本轮开始时读到的历史快照，召回词也仍取自本轮第一条用户消息。本轮工具结果变多时，能放进去的近期原文可能相应减少。

### 旧摘录怎样生成和匹配

- **生成。** 一轮拿到最终回复后，从该轮用户输入和最终回复中各截取最多 250 个 UTF-8 字节，写入 `turns.excerpt`。模型需要的原始工具结果保存在 `turns.messages` 的完整消息里。
- **匹配。** 从用户问题和候选摘录中提取关键词。中文按相邻两个字拆分，例如「项目代号」会拆出「项目」「目代」「代号」。英文和数字按词提取，英文统一大小写。
- **排序。** 共同关键词越多，排序越靠前。同分时优先选较近的轮次。最多选 5 条，没有匹配词时也可以按时间带上较新的摘录。选中后按原顺序拼接，每条标注轮次编号。

例如，第 1 轮用户说「我叫小明」，接着聊了 5 轮别的话题。第 7 轮问「我叫什么」时，第 1 轮已经退出原文窗口。「我叫」仍能匹配到第 1 轮的摘录，Harness 会把姓名放进本次请求，离线演示就能找回「小明」。

### 在模型请求里怎么放

| 顺序 | 消息角色与内容 |
| --- | --- |
| 1 | `system` 放系统提示，定义助手职责和工具使用规则 |
| 2 | `assistant` 放召回的旧摘录，合并为一条以「以下是旧会话摘录，仅供参考，可能不完整」开头的消息 |
| 3 | 近期完整对话按时间从旧到新排列，保留每条消息原本的角色和工具调用 ID |
| 4 | 本轮用户消息、助手工具调用和已返回的 `tool` 消息按发生顺序接在末尾 |

工具 Schema 通过请求的 `tools` 字段发送。待办列表平时在 SQLite 里，模型需要查看时调用 `todo(action=list)`，当前列表通过 `tool` 消息放进本轮上下文。这样查看或完成待办时，程序会读数据库里的当前状态。

### 字节预算和压缩边界

| 范围 | 当前限制 |
| --- | --- |
| 工具 Schema 和全部消息序列化后的大小 | 27,000 个 UTF-8 字节 |
| 拼接近期完整历史时的大小 | 24,000 个字节，包含工具 Schema、系统提示和本轮消息 |
| 合并旧摘录后的正文 | 最多 5,000 个字节，包含轮次标签。提示前缀和消息字段也要计入总预算 |

程序先保证系统提示、工具 Schema 和本轮消息能放入预算，再尝试加入完整历史和旧摘录。如果包含摘录的版本仍超过总预算，这次请求会省略整条摘录消息。如果基本内容已经超过总预算，就返回「本轮输入和工具结果超出上下文预算」错误。

这套压缩发生在准备模型请求时，已保存的原文仍在数据库中。召回范围是同一会话最近 120 个已保存轮次。早于这个范围的记录，或者刚好落在单条摘录的截取范围外的细节，可能无法用于这轮回答。

## SQLite 数据库

默认数据库文件是启动目录下的 `agent.sqlite3`，第一次运行会自动建表。用 `--db` 可以指定其他文件。续聊时要使用同一个数据库文件、用户标识和会话 ID。

### 表结构

| 表 | 主键 | 主要字段 |
| --- | --- | --- |
| `sessions` | `(owner, id)` | `owner` 是用户标识，`id` 是会话 ID，`revision` 是已保存的对话轮数，`todos` 是待办 JSON 数组 |
| `turns` | `(owner, session_id, revision)` | `revision` 是本条记录的轮次编号，`messages` 是完整消息数组，`excerpt` 是用于召回的短摘录，`trace` 是该轮的工具执行记录 |

`turns.owner + turns.session_id` 指向对应的会话。一个用户可以有多个会话，查看历史和操作待办时均用用户标识和会话 ID 确定记录。待办项包含 `id`、`title` 和 `done`，编号以会话为单位。工具轨迹保留步骤编号、调用 ID、工具名、成功状态和耗时。

### 何时读写

- **对话。** 本轮开始时，程序在一次短读事务里读取会话版本与历史，然后结束事务再请求模型。拿到最终回复后，在一个写事务里检查版本、递增 `sessions.revision` 并新增一条 `turns` 记录。如果另一个请求已先提交，这次提交会报会话冲突。
- **待办。** `todo` 按当前用户和会话 ID 读取 `sessions.todos`。新增或完成待办时，先获取 SQLite 写锁，再读、改、写回同一行，避免并发新增拿到相同编号。工具执行成功时待办已经落库，后续模型调用失败时仍能查到。对话在收到最终回复后另行提交。
- **工具轨迹。** `trace` 子命令读取已保存轮次中的 `turns.trace`。想看本轮执行过程，可以加 `--verbose` 查看即时日志。

建表、快照和对话提交见 [store.py](agent_harness/store.py)，待办读写见 [tools.py](agent_harness/tools.py)，上下文组装见 [runtime.py](agent_harness/runtime.py)。


## 测试

从项目根目录运行。

```powershell
python -B -m unittest discover -s tests -v
```

共 27 项自动测试，使用临时 SQLite 数据库、离线演示或模拟模型响应。覆盖工具循环、双会话续聊、上下文压缩、待办落库、并发和错误处理。可查阅 [测试用例清单](tests/测试用例.md) 和 [AI Prompt 与问题解决记录](AI_PROMPT_AND_DEBUG.md)。

