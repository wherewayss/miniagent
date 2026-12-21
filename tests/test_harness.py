import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from agent_harness.model import ChatAPI, DemoModel, ModelError, tool_reply
from agent_harness.runtime import Agent, BUDGET_BYTES, TurnError, assemble, parse_reply
from agent_harness.store import SessionConflict, Store, encode
from agent_harness.tools import default_registry


class Scripted:
    """按预先给定的顺序返回模型回复或错误，便于检查循环行为。"""
    def __init__(self, *steps):
        """准备响应序列，并分配列表记录每次收到的模型请求。"""
        self.steps = iter(steps)
        self.prompts = []

    def reply(self, messages, schemas):
        """保存本次输入，消费下一条预设回复或抛出预设异常。"""
        self.prompts.append((list(messages), schemas))
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return step


class TestAgent(unittest.TestCase):
    """验证最小 Agent 的对话、工具、存储和异常行为。"""
    def setUp(self):
        """为每条测试创建独立的临时数据库和默认会话。"""
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name) / "agent.sqlite3"
        self.store = Store(self.path)
        self.session = self.store.create("alice")
        self.registry = default_registry()
        self.agent = Agent(self.store, DemoModel(), self.registry)

    def ask(self, text):
        """向测试默认会话发送一条消息并返回最终回复。"""
        return self.agent.run("alice", self.session, text)

    def scripted(self, *steps, rounds=6):
        """创建带预设模型回复的 Agent，便于检查每次回填。"""
        model = Scripted(*steps)
        return Agent(self.store, model, self.registry, rounds), model

    def test_direct_answer(self):
        """检查纯文本回复可以结束本轮且不会产生工具轨迹。"""
        self.assertIn("你好", self.ask("你好"))
        self.assertEqual(self.store.history("alice", self.session)[0]["trace"], [])

    def test_plain_follow_up_and_reopen(self):
        """检查重开数据库后可以继续先前的文本对话。"""
        self.ask("我叫小明")
        self.agent = Agent(Store(self.path), DemoModel(), self.registry)
        self.assertIn("小明", self.ask("我叫什么"))

    def test_tool_follow_up(self):
        """检查追问可以引用上一轮的计算结果继续调用工具。"""
        self.assertIn("14", self.ask("计算 2+3*4"))
        self.assertIn("42", self.ask("再乘以3"))

    def test_multistep_weather_todo(self):
        """检查先搜天气样例再记待办的两步工具调用及其顺序。"""
        self.assertIn("上海", self.ask("查一下上海天气并记待办"))
        turn = self.store.history("alice", self.session)[0]
        self.assertEqual([event["tool"] for event in turn["trace"]], ["search", "todo"])
        self.assertEqual([event["step"] for event in turn["trace"]], [1, 2])
        self.assertIn("带伞", self.ask("查看待办"))

    def test_two_windows_and_users_are_isolated(self):
        """检查同一用户的两个窗口及不同用户的状态相互隔离。"""
        other = self.store.create("alice")
        self.ask("添加待办 写周报")
        self.assertIn("没有待办", self.agent.run("alice", other, "查看待办"))
        self.assertIn("周报", self.ask("查看待办"))
        self.assertEqual(self.store.list("bob"), [])
        with self.assertRaises(ValueError):
            self.agent.run("bob", self.session, "查看待办")

    def test_todo_completion_and_pagination(self):
        """检查待办完成状态和分页查询结果。"""
        for number in range(5):
            self.ask(f"添加待办 任务{number}")
        self.assertIn("已完成", self.ask("完成待办 1"))
        self.assertIn("已完成 任务0", self.ask("查看待办"))
        result = self.registry.execute("todo", '{"action":"list","offset":4}',
                                       self.store.snapshot("alice", self.session).todos)
        self.assertEqual(result["items"][0]["title"], "任务4")

    def test_old_history_excerpt_is_recalled(self):
        """检查近期窗口外的自我介绍仍可从旧摘录找回。"""
        self.ask("我叫小明")
        for i in range(7):
            self.ask(f"你好 {i}")
        self.assertIn("小明", self.ask("我叫什么"))

    def test_large_history_retains_pairs_and_respects_budget(self):
        """检查压缩后的输入遵守大小预算，并保留完整的工具调用与结果。"""
        for _ in range(7):
            self.ask("计算 3*8")
        snapshot = self.store.snapshot("alice", self.session)
        schemas = self.registry.schemas()
        messages = assemble(snapshot, [{"role": "user", "content": "请接着算"}], schemas)
        self.assertLessEqual(len(encode([schemas, messages]).encode("utf-8")), BUDGET_BYTES)
        self.assertEqual(sum(message["role"] == "tool" for message in messages), 4)
        for i, message in enumerate(messages):
            if message["role"] == "tool":
                self.assertEqual(message["tool_call_id"], messages[i - 1]["tool_calls"][0]["id"])
        self.assertEqual(len(self.store.history("alice", self.session)), 7)

    def test_tool_argument_errors_reach_model_and_loop_continues(self):
        """检查非法 JSON 被回填成工具错误，模型随后可以改正并继续。"""
        invalid = tool_reply("calculator", expression="1+2")
        invalid["tool_calls"][0]["function"]["arguments"] = "{bad"
        agent, model = self.scripted(invalid, tool_reply("calculator", expression="1+2"),
                                     {"content": "结果 3"})
        self.assertEqual(agent.run("alice", self.session, "算一下"), "结果 3")
        self.assertFalse(json.loads(model.prompts[1][0][-1]["content"])["ok"])
        self.assertTrue(json.loads(model.prompts[2][0][-1]["content"])["ok"])

    def test_two_calls_have_matching_results_and_no_hidden_reasoning(self):
        """检查两次调用各自匹配结果，只保留可见的助手说明。"""
        response = tool_reply("calculator", expression="12 / 2")
        response["content"] = "先计算再查询。"
        response["reasoning_content"] = "internal"
        response["tool_calls"].extend(tool_reply("search", query="SQLite")["tool_calls"])
        agent, model = self.scripted(response, {"content": "完成"})
        agent.run("alice", self.session, "计算并搜索")
        assistant, first, second = model.prompts[1][0][-3:]
        self.assertNotIn("reasoning_content", assistant)
        self.assertEqual(assistant["content"], "先计算再查询。")
        self.assertEqual([call["id"] for call in assistant["tool_calls"]],
                         [first["tool_call_id"], second["tool_call_id"]])

    def test_unknown_tools_and_unsafe_calculator_input(self):
        """检查未知工具、非法算式和除零会得到失败反馈。"""
        agent, _ = self.scripted(tool_reply("undefined"), {"content": "工具不可用"})
        self.assertEqual(agent.run("alice", self.session, "运行工具"), "工具不可用")
        self.assertIn("失败", self.ask("计算 len([1,2])"))
        self.assertIn("失败", self.ask("计算 1/0"))

    def test_round_limit_preserves_saved_todo(self):
        """已执行的待办已保存，达到轮次上限时结束对话。"""
        agent, _ = self.scripted(tool_reply("todo", action="add", title="写周报"),
                                 tool_reply("todo", action="list"), rounds=2)
        with self.assertRaises(TurnError):
            agent.run("alice", self.session, "执行")
        self.assertEqual(self.store.history("alice", self.session), [])
        self.assertEqual(self.store.snapshot("alice", self.session).todos[0]["title"], "写周报")

    def test_model_failure_preserves_saved_todo(self):
        """模型中途失败时，可以用新连接读到已保存的待办。"""
        agent, _ = self.scripted(tool_reply("todo", action="add", title="写周报"),
                                 ModelError("模拟服务错误"))
        with self.assertRaises(ModelError):
            agent.run("alice", self.session, "执行")
        reopened = Store(self.path)
        self.assertEqual(reopened.snapshot("alice", self.session).todos[0]["title"], "写周报")
        self.assertEqual(reopened.history("alice", self.session), [])

    def test_same_session_stale_writer_cannot_overwrite(self):
        """检查过期会话快照无法覆盖其他请求已保存的改动。"""
        stale = self.store.snapshot("alice", self.session)
        self.ask("添加待办 保留下来")
        with self.assertRaises(SessionConflict):
            self.store.commit("alice", self.session, stale, [], "过期结果", [])
        self.assertIn("保留下来", self.ask("查看待办"))

    def test_duplicate_tool_id_rejected(self):
        """检查同一个工具调用 ID 重复出现时会被拒绝。"""
        response = tool_reply("calculator", expression="1+2")
        response["tool_calls"].extend(response["tool_calls"][:])
        with self.assertRaises(ModelError):
            parse_reply(response, set())


class TestChatAPI(unittest.TestCase):
    """用替身 HTTP 响应验证模型接口，无需网络或真实密钥。"""
    def test_openai_wire_contract_with_stubbed_http(self):
        """检查兼容请求的 URL、工具 Schema 和自动工具选择参数。"""
        client = ChatAPI("https://provider.invalid/v1", "example")
        client.opener = Mock()
        message = tool_reply("calculator", expression="6*7")
        client.opener.open.return_value = io.BytesIO(encode({
            "choices": [{"message": message, "finish_reason": "tool_calls"}]
        }).encode("utf-8"))
        schemas = default_registry().schemas()
        self.assertEqual(client.reply([{"role": "user", "content": "6*7"}], schemas), message)
        request = client.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://provider.invalid/v1/chat/completions")
        body = json.loads(request.data)
        self.assertEqual(body["tools"], schemas)
        self.assertEqual(body["tool_choice"], "auto")
        self.assertFalse(body["stream"])

    def test_deepseek_chat_loop_without_thinking(self):
        """检查 DeepSeek 非思考模式下的工具调用和结果回填。"""
        user, reply = "alice", tool_reply("calculator", expression="6*7")
        with tempfile.TemporaryDirectory() as path:
            store = Store(Path(path) / "agent.sqlite3")
            session = store.create(user)
            client = ChatAPI("https://api.deepseek.com", "test-model", provider="deepseek")
            client.opener = Mock()
            client.opener.open.side_effect = [
                io.BytesIO(encode({"choices": [{"message": reply, "finish_reason": "tool_calls"}]}).encode()),
                io.BytesIO(encode({
                    "choices": [{"message": {"content": "答案是 42"}, "finish_reason": "stop"}]
                }).encode("utf-8")),
            ]
            self.assertIn("42", Agent(store, client, default_registry()).run(user, session, "算 6*7"))
            request = client.opener.open.call_args.args[0]
            body = json.loads(request.data)
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertEqual(body["max_tokens"], 900)
            self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
            assistant, result = body["messages"][-2:]
            self.assertNotIn("reasoning_content", assistant)
            self.assertEqual(result["tool_call_id"], assistant["tool_calls"][0]["id"])
            self.assertEqual(json.loads(result["content"])["data"]["value"], 42)

    def test_openai_completion_budget(self):
        """检查 OpenAI 的输出预算参数和授权头格式。"""
        client = ChatAPI("https://api.openai.com/v1", "test-model", "test-key")
        client.opener = Mock()
        client.opener.open.return_value = io.BytesIO(
            b'{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'
        )
        client.reply([], [])
        request = client.opener.open.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(body["max_completion_tokens"], 900)
        self.assertNotIn("thinking", body)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")

    def test_truncated_provider_response_is_not_executed(self):
        """检查被截断的模型回复会报错，避免把部分回复当成成功。"""
        client = ChatAPI("https://provider.invalid/v1", "example")
        client.opener = Mock()
        client.opener.open.return_value = io.BytesIO(
            b'{"choices":[{"message":{"content":"partial"},"finish_reason":"length"}]}'
        )
        with self.assertRaises(ModelError):
            client.reply([], [])


if __name__ == "__main__":
    unittest.main()

