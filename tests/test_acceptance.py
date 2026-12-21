"""按笔试题验收 CLI、工具调用、会话隔离和上下文边界。"""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from agent_harness.model import ModelError, tool_reply
from agent_harness.runtime import Agent, BUDGET_BYTES, MEMORY_PREFIX, TurnError
from agent_harness.store import Store, encode
from agent_harness.tools import ToolError, default_registry


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestAcceptance(unittest.TestCase):
    """使用临时 SQLite 数据库验证笔试题的功能和边界。"""

    def setUp(self):
        """为每个用例创建独立的数据库和会话。"""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "agent.sqlite3"
        self.store = Store(self.db_path)
        self.owner = "alice"
        self.session = self.store.create(self.owner)
        self.registry = default_registry()

    def cli(self, *args):
        """启动独立的 CLI 进程，并返回标准输出。"""
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "agent_harness", "--db",
             str(self.db_path), "--user", self.owner, *args],
            cwd=PROJECT_ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_cli_resumes_two_windows_and_keeps_todos_separate(self):
        """运行题目中的两个窗口，并用新进程分别续聊和查看轨迹。"""
        weather_window = self.session
        report_window = self.cli("new")
        self.assertNotEqual(weather_window, report_window)

        self.assertIn("上海", self.cli("ask", weather_window, "查一下上海天气并记待办"))
        self.assertIn("写周报", self.cli("ask", report_window, "添加待办 写周报"))

        weather_todos = self.cli("ask", weather_window, "查看待办")
        report_todos = self.cli("ask", report_window, "查看待办")
        self.assertIn("带伞", weather_todos)
        self.assertNotIn("写周报", weather_todos)
        self.assertIn("写周报", report_todos)
        self.assertNotIn("带伞", report_todos)

        weather_trace = json.loads(self.cli("trace", weather_window).splitlines()[0])["trace"]
        self.assertEqual([step["tool"] for step in weather_trace], ["search", "todo"])
        self.assertTrue(all(step["ok"] for step in weather_trace))
        self.assertTrue(all(step["elapsed_ms"] >= 0 for step in weather_trace))

    def test_registered_schema_reaches_the_model(self):
        """检查运行时把三个工具的名称、描述和参数声明传给模型。"""
        model = Mock()
        model.reply.return_value = {"content": "你好"}
        agent = Agent(self.store, model, self.registry)
        self.assertEqual(agent.run(self.owner, self.session, "你好"), "你好")

        _, schemas = model.reply.call_args.args
        functions = {schema["function"]["name"]: schema["function"] for schema in schemas}
        required = {"calculator": "expression", "search": "query", "todo": "action"}
        self.assertEqual(set(functions), set(required))
        for name, field in required.items():
            with self.subTest(tool=name):
                function = functions[name]
                self.assertTrue(function["description"].strip())
                self.assertIn(field, function["parameters"]["properties"])
                self.assertIn(field, function["parameters"]["required"])
                self.assertFalse(function["parameters"]["additionalProperties"])

    def test_invalid_tool_arguments_are_rejected_without_writing_todos(self):
        """拒绝空标题、错误的分页值及模型额外提供的会话 ID。"""
        inputs = (
            {"action": "add", "title": "  "},
            {"action": "list", "offset": -1},
            {"action": "list", "offset": True},
            {"action": "add", "title": "写周报", "session_id": "another-session"},
        )
        for args in inputs:
            with self.subTest(args=args), self.assertRaises(ToolError):
                self.registry.execute("todo", encode(args), [], store=self.store,
                                      owner=self.owner, session_id=self.session)
        self.assertEqual(self.store.snapshot(self.owner, self.session).todos, [])

    def test_large_turns_use_excerpts_when_raw_history_exceeds_budget(self):
        """保存三轮长对话，验证组装时压缩最早一轮并且原文仍能读取。"""
        questions = [
            "项目代号青鸟。" + "甲" * 1200,
            "第二轮。" + "乙" * 1200,
            "第三轮。" + "丙" * 1200,
        ]
        replies = [{"content": char * 1700} for char in ("春", "夏", "秋")]
        model = Mock()
        model.reply.side_effect = [*replies, {"content": "收到"}]
        agent = Agent(self.store, model, self.registry)

        for question in questions:
            agent.run(self.owner, self.session, question)
        agent.run(self.owner, self.session, "项目代号是什么？")

        messages, schemas = model.reply.call_args.args
        self.assertLessEqual(len(encode([schemas, messages]).encode("utf-8")), BUDGET_BYTES)
        contents = [message["content"] for message in messages]
        self.assertNotIn(questions[0], contents)
        self.assertIn(questions[1], contents)
        self.assertIn(questions[2], contents)
        memory = next(content for content in contents if content.startswith(MEMORY_PREFIX))
        self.assertIn("项目代号青鸟", memory)
        history = self.store.history(self.owner, self.session)
        self.assertEqual(history[0]["messages"][0]["content"], questions[0])

    def test_invalid_model_reply_does_not_save_a_turn(self):
        """模型缺少答案或工具调用字段时，返回错误且不保存伪造的对话。"""
        model = Mock()
        agent = Agent(self.store, model, self.registry)
        for reply in ({"content": "   "}, {"tool_calls": [{"id": "call_1"}]}):
            with self.subTest(reply=reply):
                model.reply.return_value = reply
                with self.assertRaises(ModelError):
                    agent.run(self.owner, self.session, "执行")
        self.assertEqual(self.store.history(self.owner, self.session), [])

    def test_default_round_limit_stops_further_tool_calls(self):
        """模型持续要求添加待办时，第六次调用模型后停止工具执行。"""
        model = Mock()
        model.reply.side_effect = [
            tool_reply("todo", action="add", title=f"事项 {number}") for number in range(1, 7)
        ]
        agent = Agent(self.store, model, self.registry)
        with self.assertRaisesRegex(TurnError, "调用上限"):
            agent.run(self.owner, self.session, "执行")
        self.assertEqual(model.reply.call_count, 6)
        todos = self.store.snapshot(self.owner, self.session).todos
        self.assertEqual([todo["title"] for todo in todos], [f"事项 {n}" for n in range(1, 6)])

    def test_todo_is_in_sqlite_before_model_writes_its_final_reply(self):
        """在模型第二次收到请求时，直接查 SQLite 核对待办和所属会话。"""
        call = tool_reply("todo", action="add", title="先落库")

        def reply(messages, schemas):
            """第一次要求添加待办，第二次确认工具写入后才返回最终回复。"""
            if messages[-1]["role"] == "user":
                return call
            with closing(sqlite3.connect(self.db_path)) as db:
                row = db.execute(
                    "SELECT todos FROM sessions WHERE owner = ? AND id = ?",
                    (self.owner, self.session),
                ).fetchone()
            self.assertEqual(json.loads(row[0]), [{"id": 1, "title": "先落库", "done": False}])
            self.assertEqual(self.store.history(self.owner, self.session), [])
            self.assertEqual(messages[-1]["tool_call_id"], call["tool_calls"][0]["id"])
            return {"content": "已添加"}

        model = Mock()
        model.reply.side_effect = reply
        self.assertEqual(Agent(self.store, model, self.registry).run(
            self.owner, self.session, "添加待办 先落库"
        ), "已添加")
        self.assertEqual(model.reply.call_count, 2)
        self.assertEqual(len(self.store.history(self.owner, self.session)), 1)

    def test_concurrent_todo_additions_keep_every_item(self):
        """并发写入同一会话时，检查每条待办都保留且编号唯一。"""
        def add(index):
            """通过工具注册器执行一次待办新增。"""
            return self.registry.execute(
                "todo", encode({"action": "add", "title": f"并发事项 {index}"}), [],
                store=self.store, owner=self.owner, session_id=self.session,
            )["item"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            items = list(pool.map(add, range(8)))
        self.assertEqual(sorted(item["id"] for item in items), list(range(1, 9)))
        saved = Store(self.db_path).snapshot(self.owner, self.session).todos
        self.assertCountEqual(saved, items)


if __name__ == "__main__":
    unittest.main()

