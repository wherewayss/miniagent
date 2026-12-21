# AI Prompt 与问题解决记录

**2026 年 Agent Harness 技术笔试 · Vibe Coding（最小可用 Agent）**

项目：`agent_harness`（仅标准库）　配套：README、源码、`tests/test_harness.py`

## 一、AI 使用方式与原则

本项目使用 AI 对话助手辅助开发，方式以"方案讨论、草稿生成、严格评审"为主。整体分工是：需求拆解、模块边界、预算与一致性等关键数值和语义由本人决策；AI 负责提供备选方案、协议 checklist 和代码草稿；所有代码落库前经过本人阅读、修改和测试验证。

三条原则：

1. 先问设计再要代码，避免直接生成一版能跑但结构失控的实现。
2. 每个 Prompt 都带上具体约束（字节预算、并发场景、安全边界），减少泛泛而谈的回答。
3. 开发后期把 AI 当 reviewer 用，专挑一致性和安全问题，本记录中最重要的一次返工（Q6）就来自评审而非生成。

## 二、关键 Prompt 记录

以下按开发顺序记录 10 条关键 Prompt，包含原始输入、AI 输出要点以及本人的取舍。中间大量逐行调试类的短对话从略。

### P1　需求拆解与模块边界（先设计，后写码）

**我的 Prompt：**

> 笔试要求不依赖 langgraph / openhands 这类框架，自己实现最小 Agent：基本 loop（判断直接回复还是调用工具）、至少 calculator / search / todo 三个工具且必须有 Schema 注册机制、多 session 隔离、context 管理与基础压缩、异常处理和工具 trace，并配测试。先不要写代码，帮我拆模块，说清每个模块的输入输出和最小闭环，并指出最容易踩坑的地方。

**AI 输出要点：** 给出 model（模型适配）、runtime（Agent 循环）、store（持久化）、tools（工具注册）、CLI 五层划分，loop 以"模型回复不含 tool_calls"作为结束条件。

**我的判断与落地：** 采用五层划分。额外决定只依赖 Python 标准库，HTTP 用 urllib 而不是 openai SDK：一方面贴合"从零实现"，另一方面测试里可以直接替换 opener，无需网络与真实密钥。

### P2　工具注册与模型输出校验

**我的 Prompt：**

> OpenAI 兼容的 function calling 里，模型返回的 tool_calls 我要校验哪些字段才能安全执行？给我一个 checklist，再给 Tool dataclass + Registry 的草稿，要求每个工具有 name、description、参数 Schema，服务端必须二次校验参数，不能信任模型。

**AI 输出要点：** 给出 checklist：type 必须为 function、id 合法且不重复、name 在注册表内、arguments 必须是字符串且可解析为 JSON、单步调用数量上限、空内容且空调用要拒绝。

**我的判断与落地：** 全部采纳并量化：单步最多 4 个调用，call_id 限 1–128 字符且本轮内唯一，工具名 1–64 字符，arguments 不超过 2048 字节，模型文本不超过 6000 字节；工具参数按 Schema 校验必填、未知字段、类型、长度、枚举和整数范围。

### P3　calculator 的安全求值

**我的 Prompt：**

> calculator 不能用 eval。用 ast 写一个白名单求值器：只支持数字、括号、一元正负号和 + - * / // % **，必须挡住 `__import__`、属性访问、函数调用、超长表达式以及 9**9**9 这种爆炸式运算。另外帮我兼容中文符号 ×÷（）和全角减号。

**AI 输出要点：** 给出 match/case 遍历语法树的版本，非白名单节点直接报错。

**我的判断与落地：** 在此基础上加三道资源闸门：语法树节点超过 64 拒绝、指数绝对值大于 12 拒绝、结果超出 ±10^60 拒绝；SyntaxError / ArithmeticError / RecursionError 统一转成 ToolError 回填给模型，而不是让整轮崩溃。

### P4　session 隔离与表结构

**我的 Prompt：**

> 场景是用户 A 开两个窗口：窗口 1 查天气记待办，窗口 2 写周报记待办，两个 session 完全独立，A 可以随时接着任意一个窗口聊。用 SQLite 设计表结构，待办必须属于 session，历史要能完整回放，包括工具调用轨迹。

**AI 输出要点：** 给出 sessions(owner, id, revision, todos) 与 turns(owner, session_id, revision, messages, excerpt, trace) 两张表。

**我的判断与落地：** 采用。用 (owner, id) 复合主键做用户隔离，所有读写都带 owner 条件；history 先校验会话归属，避免拿到别人的 session ID 就能读历史。

### P5　context 预算与基础压缩

**我的 Prompt：**

> context 只要基础压缩，不要复杂方案。我的思路：按 UTF-8 字节做总预算，最近几轮完整保留，更早的轮次只留摘要，用户追问时按关键词召回几条旧摘要。帮我评估：这个思路会不会把 tool_calls 和对应的 tool 结果拆开导致接口 400？中文没有空格，关键词怎么提取比较靠谱？

**AI 输出要点：** 确认拆对是主要风险，建议以"完整轮次"为最小保留单位；中文可用二字滑窗 bigram，配合英文词和数字做交集打分。

**我的判断与落地：** 落地为：总预算 27000 字节，近期窗口再预留 3000 字节；最近 4 轮给原文，更早的最多 120 轮只留每轮 250 字摘要；按"相关度、轮次"排序取前 5 条，拼成一条明确标注"仅供参考"的 assistant 参考消息，整体再截到 5000 字节；若放入后超预算，则退化为不带摘录。

### P6　并发提交的最简防护

**我的 Prompt：**

> 同一个 session 如果同时有两个请求在跑，后提交的会不会把先提交的待办和历史覆盖掉？给我一个最简、不需要引入消息队列的方案。

**AI 输出要点：** 建议乐观锁：读快照时记录 revision，提交时 UPDATE ... WHERE revision = 旧值，影响行数不为 1 即视为冲突。

**我的判断与落地：** 采纳，冲突时抛 SessionConflict 并回滚，提示用户查看后重发。后续评审发现这只解决了历史覆盖，待办一致性还需要单独处理，见问题记录 Q6。

### P7　真实模型联调与请求安全

**我的 Prompt：**

> 我要同时兼容 DeepSeek 和 OpenAI 的 chat completions，非流式。两家在 max_tokens、思考模式、finish_reason 上有哪些差异？请求层有哪些安全和健壮性问题是必须做的？

**AI 输出要点：** 指出 OpenAI 新接口用 max_completion_tokens，DeepSeek 用 max_tokens 且可关闭 thinking；finish_reason 为 length 表示输出被截断。

**我的判断与落地：** 按 provider 适配参数，DeepSeek 显式关闭思考；请求层强制 HTTPS（仅本地回环允许 HTTP）、URL 不允许内嵌凭据、禁止跟随重定向避免授权头外发、响应限制 256KB、finish_reason 只接受 stop / tool_calls 且必须与 tool_calls 字段一致。

### P8　CLI 与异常体验

**我的 Prompt：**

> 给我一个 CLI：new / list / ask / chat / trace 五个子命令，全局参数 --db --user --live --verbose；不带 --live 时用离线规则模型，方便无网络演示。业务错误不要打印堆栈，统一输出"错误：..."到 stderr，Ctrl+C 返回 130。

**AI 输出要点：** 给出 argparse 子命令结构和统一异常兜底。

**我的判断与落地：** 补充 ERRORS 元组集中管理预期异常；chat 的 REPL 内层再捕获一次，保证单条消息失败（如模型超时、会话冲突）不会把整个会话踢出。

### P9　测试矩阵设计

**我的 Prompt：**

> 帮我列一份测试矩阵：不依赖网络和真实 key，用脚本化假模型覆盖基本 loop、多步工具、纯对话追问、带工具追问、session 与用户隔离、压缩与召回、异常路径、并发冲突，以及 HTTP 层的协议细节。

**AI 输出要点：** 给出按模块分组的用例清单，HTTP 层用 Mock opener 喂字节流。

**我的判断与落地：** 实现为 27 个 unittest 用例；假模型会记录每次收到的 prompt，因此可以断言"工具错误是否被回填""调用 ID 与结果是否一一对应"这类交互细节，而不只是看最终回复。

### P10　让 AI 做评审，而不是只做生成

**我的 Prompt：**

> 以严格 reviewer 的身份审这版实现，重点找：状态一致性、上下文预算漏洞、注入面、密钥泄露风险、被吞掉的异常。按严重度排序，不要夸。

**AI 输出要点：** 最重要的一条：待办只在最终回复时随轮次一起提交，模型中途失败或达到轮次上限时，已经执行成功的待办会丢失。

**我的判断与落地：** 接受并重构（见 Q6）。这类"跨步骤的一致性语义"问题，生成阶段很难自己暴露，评审 Prompt 的收益明显高于再生成一版代码。

## 三、问题解决记录

按"现象—定位—方案—验证"记录开发中实际解决的关键问题，验证一栏均对应 `tests/test_harness.py` 中的用例。

### Q1　压缩历史时把工具调用和结果拆开，接口直接 400

- **现象：** 对话变长后一旦按条数截断，模型请求报"tool 消息找不到对应的 tool_calls"。
- **定位：** 截断单位是单条 message，assistant 的 tool_calls 与其 tool 结果可能被切到窗口两侧。
- **方案：** 以完整轮次为最小单位保留近期历史；一旦某轮放不进预算，之后的旧轮次全部只保留摘要，不再出现半个工具交互。
- **验证：** `test_large_history_retains_pairs_and_respects_budget` 逐条断言 tool 消息与前一条 assistant 的 call id 对应，且总字节数不超预算。

### Q2　中文按字符截断，预算失真且出现乱码

- **现象：** 按字符数估算时中文实际字节数约为三倍，预算被打爆；直接切字节又会产生半个 UTF-8 字符。
- **方案：** 统一用 UTF-8 字节计量；clip 先 encode 再切片，decode 时用 `errors="ignore"` 丢掉不完整字符并补省略号。
- **验证：** 压缩、摘要、用户输入长度（4000 字节）、工具结果回填（3000 字节）全部走同一套字节口径。

### Q3　模型输出不合规：空回复、重复调用 ID、参数不是 JSON

- **现象：** 联调时出现过 content 为空且无 tool_calls、同一 id 发起两次调用、arguments 截断成半个 JSON。
- **方案：** parse_reply 做严格协议校验，结构性问题直接 ModelError；参数 JSON 解析失败不中断 loop，而是封装成 `{"ok": false, "error": ...}` 回填，让模型下一步自我修正。
- **验证：** `test_duplicate_tool_id_rejected`、`test_tool_argument_errors_reach_model_and_loop_continues`（断言第一次回填 ok=false，修正后 ok=true）。

### Q4　算式注入与资源耗尽

- **现象：** 初版图省事用 eval，构造 `len([1,2])`、`__import__("os")` 之类输入即越权。
- **方案：** 改为 ast 白名单求值，仅允许数字、一元正负与七种双目运算；叠加节点数、指数、结果范围三道闸门，除零等算术异常也统一转成工具失败。
- **验证：** `test_unknown_tools_and_unsafe_calculator_input` 覆盖未注册工具、非法算式和除零。

### Q5　同一 session 并发提交互相覆盖

- **现象：** 两个请求基于同一份快照提交，后写覆盖先写，历史与待办丢失。
- **方案：** sessions.revision 乐观锁：提交时带旧版本号更新，rowcount 不为 1 即抛 SessionConflict，事务整体回滚。
- **验证：** `test_same_session_stale_writer_cannot_overwrite` 用过期快照提交，断言冲突且已保存内容不受影响。

### Q6　模型中途失败丢失已执行待办，且待办编号存在竞争

- **现象：** 初版把待办放在内存快照里、最终回复时才随轮次提交。一旦模型第二步报错或达到轮次上限，第一步已经成功"添加待办"的结果就消失了，但用户已经看到了工具执行日志。
- **定位：** 这是 AI 评审（P10）指出的核心问题：工具副作用的提交时机与轮次提交绑定，语义不一致；同时两个请求各自在内存里取 len(todos)+1 作为新 ID，会拿到相同编号。
- **方案：** todo 的写操作改为独立短事务即时落库：BEGIN IMMEDIATE 先拿写锁，再读—改—写，消除编号竞争；owner 与 session_id 由运行时注入，模型只能提供 action / title / id。轮次消息与 trace 仍在最终回复时提交，并保留乐观锁。
- **验证：** `test_round_limit_preserves_saved_todo` 与 `test_model_failure_preserves_saved_todo`：两种失败路径下待办均已保存，且不产生残缺轮次。

### Q7　超出近期窗口后，"我叫什么"这类追问失效

- **现象：** 自我介绍发生在十几轮之前，近期窗口早已不含该轮，模型只能回答不知道。
- **方案：** 每轮落库时生成"用户/回复"各 250 字的摘要；召回时用英文词 + 中文 bigram 与当前输入求交集打分，同分取较新轮次，前 5 条按时间序拼成一条明确标注"旧会话摘录，仅供参考"的参考消息，与系统提示和近期原文区分。
- **验证：** `test_old_history_excerpt_is_recalled`（隔 7 轮仍能召回名字）、`test_plain_follow_up_and_reopen`（重开数据库后续聊）、`test_tool_follow_up`（"再乘以3"引用上一轮计算结果）。

### Q8　截断的模型响应被当成成功，以及密钥泄露面

- **现象：** 输出达到 token 上限时响应并不完整，若照常执行其中的工具调用，相当于执行"半条指令"。
- **方案：** finish_reason 仅接受 stop / tool_calls，length 等一律 ModelError；响应超 256KB 拒绝解析。密钥只从 .env 或环境变量读取，.env 加入 .gitignore；当系统环境变量把 API 地址改到别的服务商时，主动丢弃 .env 里的 key 和 provider，防止把密钥发给错误的对端。
- **验证：** `test_truncated_provider_response_is_not_executed`；仓库中不包含任何真实密钥。

### Q9　不同服务商的请求参数差异导致联调失败

- **现象：** 同一套请求体在 DeepSeek 可用、在 OpenAI 报参数错误；DeepSeek 思考模式下还会多返回 reasoning_content。
- **方案：** 按 provider 适配：OpenAI 用 max_completion_tokens，其余用 max_tokens；DeepSeek 显式 thinking=disabled；回填上下文时只保留可见 content 与 tool_calls，不把 reasoning_content 回传。
- **验证：** `test_deepseek_chat_loop_without_thinking`、`test_openai_completion_budget`、`test_two_calls_have_matching_results_and_no_hidden_reasoning`。

## 四、测试与验证

测试不依赖网络与真实密钥：模型用脚本化假模型或离线 DemoModel，HTTP 用 Mock opener 喂字节流。执行命令：

```bash
python -m unittest discover -s tests -v
```

结果：**27 个用例全部通过（OK）**。覆盖情况如下：

| 类别 | 验证点 | 代表用例 |
| --- | --- | --- |
| 基本 loop | 直接回复无工具轨迹；先 search 再 todo 的两步调用顺序正确 | test_direct_answer / test_multistep_weather_todo |
| 追问与记忆 | 纯对话追问、带工具追问、跨窗口重开、旧摘要召回 | test_plain_follow_up_and_reopen / test_tool_follow_up / test_old_history_excerpt_is_recalled |
| session 隔离 | 同用户两窗口互不影响，不同用户互不可见 | test_two_windows_and_users_are_isolated |
| context 管理 | 预算不超标、工具调用成对保留 | test_large_history_retains_pairs_and_respects_budget |
| 异常与协议 | 非法参数回填后续跑、重复 ID 拒绝、未知工具、截断响应 | test_tool_argument_errors... / test_duplicate_tool_id_rejected / test_truncated_provider_response... |
| 一致性 | 乐观锁冲突、失败路径下待办不丢 | test_same_session_stale_writer_cannot_overwrite / test_model_failure_preserves_saved_todo |
| HTTP 协议 | DeepSeek / OpenAI 参数差异、授权头、工具结果回填 | TestChatAPI 全部用例（Mock HTTP，无网络） |

## 五、复盘与后续改进

AI 帮助最大的环节：协议细节 checklist（function calling 字段、服务商参数差异）、安全求值器草稿、以及后期评审。AI 不能替代的判断：一致性语义（副作用何时提交）、预算数值与降级顺序、校验的严格程度——这些都直接决定系统行为，必须由人拍板并配测试。

已知不足与改进方向：search 目前为离线 mock，可替换为真实检索但需保留来源标注；旧轮次摘要只是简单截取，可升级为模型摘要并增加结构化事实抽取；存储为单机 SQLite，多实例部署时需要换成支持行锁的数据库；尚未实现异步工具与流式输出，loop 目前是同步串行，后续可在 runtime 中引入任务状态与事件通知。
