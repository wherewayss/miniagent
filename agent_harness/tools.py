"""Tools with schema registration and server-side argument validation."""

import ast
import json
import operator
from contextlib import closing
from dataclasses import dataclass
from typing import Callable

from .store import encode


class ToolError(ValueError):
    """表示工具参数不合法，或本次工具操作无法完成。"""
    pass


@dataclass(frozen=True)
class Tool:
    """描述可供模型调用的工具，包含参数规范和实际执行函数。"""
    name: str
    description: str
    properties: dict
    required: tuple[str, ...]
    run: Callable

    def schema(self):
        """把工具定义转换成 Chat Completions 接受的函数 Schema。"""
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": {
                "type": "object", "properties": self.properties,
                "required": list(self.required), "additionalProperties": False,
            },
        }}

    def validate(self, args):
        """按注册的规范检查参数对象的字段、类型和取值范围。"""
        if not isinstance(args, dict):
            raise ToolError("参数必须是 JSON 对象")
        if not set(self.required) <= args.keys() or not args.keys() <= self.properties.keys():
            raise ToolError("缺少必填参数或存在未知参数")
        for key, value in args.items():
            rules = self.properties[key]
            if rules["type"] == "string":
                if not isinstance(value, str) or not value.strip():
                    raise ToolError(f"{key} 必须是非空字符串")
                if len(value) > rules.get("maxLength", len(value)):
                    raise ToolError(f"{key} 超出长度限制")
            if rules["type"] == "integer":
                if type(value) is not int or not rules["minimum"] <= value <= rules["maximum"]:
                    raise ToolError(f"{key} 超出整数范围")
            if "enum" in rules and value not in rules["enum"]:
                raise ToolError(f"{key} 不属于允许值")


class Registry:
    """管理已注册工具，并把模型的调用分发给对应函数。"""
    def __init__(self):
        """创建一张空的工具表，以工具名称为键。"""
        self.tools = {}

    def register(self, tool):
        """登记一个工具，同时防止同名工具被无意覆盖。"""
        if tool.name in self.tools:
            raise ValueError(f"工具重复注册 {tool.name}")
        self.tools[tool.name] = tool

    def schemas(self):
        """返回全部已注册工具的 Schema，交给模型选用。"""
        return [tool.schema() for tool in self.tools.values()]

    def execute(self, name, raw_args, todos, *, store=None, owner=None, session_id=None):
        """找到指定工具，解析 JSON 参数，通过校验后再执行。"""
        if name not in self.tools:
            raise ToolError("未注册的工具")
        try:
            args = json.loads(raw_args)
        except (ValueError, RecursionError) as exc:
            raise ToolError("参数不是有效的 JSON") from exc
        tool = self.tools[name]
        tool.validate(args)
        if tool.run is todo:
            return todo(args, todos, store=store, owner=owner, session_id=session_id)
        return tool.run(args, todos)


BINARY_OPERATIONS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}


def evaluate(node):
    """按数字、正负号、双目运算三种情况计算语法树。"""
    match node:
        case ast.Constant(value=number) if type(number) in (int, float):
            result = number
        case ast.UnaryOp(op=ast.UAdd(), operand=operand):
            return evaluate(operand)
        case ast.UnaryOp(op=ast.USub(), operand=operand):
            return -evaluate(operand)
        case ast.BinOp(left=left, op=op, right=right) if type(op) in BINARY_OPERATIONS:
            first, second = evaluate(left), evaluate(right)
            if isinstance(op, ast.Pow) and abs(second) > 12:
                raise ToolError("指数绝对值须小于等于 12")
            result = BINARY_OPERATIONS[type(op)](first, second)
        case _:
            raise ToolError("仅支持数字、括号和算术运算")

    if type(result) not in (int, float) or not (-10**60 <= result <= 10**60):
        raise ToolError("计算结果超出支持范围")
    return result


def calculator(args, _todos):
    """接收一个算式并返回计算结果。"""
    expr = args["expression"].strip().translate(str.maketrans("×÷（）−", "*/()-"))
    try:
        tree = ast.parse(expr, mode="eval")
        if sum(1 for _ in ast.walk(tree)) > 64:
            raise ToolError("表达式太复杂")
        return {"expression": expr, "value": evaluate(tree.body)}
    except (SyntaxError, ArithmeticError, RecursionError) as exc:
        raise ToolError("表达式无效或无法计算") from exc


FIXTURES = (
    ("北京", "北京天气样例", "晴，18°C，适合步行。"),
    ("上海", "上海天气样例", "有阵雨，21°C，出门可带伞。"),
    ("广州", "广州天气样例", "多云，25°C，午后较暖。"),
    ("厦门", "厦门天气样例", "多云，23°C，沿海风力偏大。"),
    ("周报", "周报模板", "按已完成、进行中、风险和下周计划组织。"),
    ("sqlite", "SQLite 样例", "支持事务和持久化，适合本地应用。"),
)


def search(args, _todos):
    """在固定的离线样例中做关键词匹配，返回最多三条结果。"""
    query = args["query"].casefold()
    hits = [
        {"title": title, "snippet": snippet}
        for key, title, snippet in FIXTURES if key in query
    ]
    return {"source": "mock_search", "hits": hits[:3]}


def todo(args, todos, *, store=None, owner=None, session_id=None):
    """按用户和会话读取待办，并立即保存添加或完成操作。"""
    if store is None:
        return apply_todo(args, todos)

    # 用户和会话来自运行时，模型只提供 action、title、id 等工具参数。
    with closing(store.connect()) as db, db:
        writes = args["action"] != "list"
        if writes:
            # 先取得写锁，再读并修改，防止两个请求拿到同一个待办编号。
            db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT todos FROM sessions WHERE owner = ? AND id = ?",
            (owner, session_id),
        ).fetchone()
        if row is None:
            raise ToolError("找不到此用户的会话")
        saved_todos = json.loads(row[0])
        result = apply_todo(args, saved_todos)
        if writes:
            db.execute("UPDATE sessions SET todos = ? WHERE owner = ? AND id = ?",
                       (encode(saved_todos), owner, session_id))
        return result


def apply_todo(args, todos):
    """根据工具参数新增、查看或完成待办，返回工具结果。"""
    action = args["action"]
    fields = {"add": {"title"}, "complete": {"id"}, "list": {"offset"}}
    if args.keys() - {"action"} - fields[action]:
        raise ToolError(f"{action} 收到了无关字段")
    if action == "list":
        offset = args.get("offset", 0)
        items = todos[offset:offset + 4]
        end = offset + len(items)
        return {"items": items, "total": len(todos), "next_offset": end if end < len(todos) else None}
    if action == "add":
        if "title" not in args:
            raise ToolError("添加待办需要 title")
        if len(todos) >= 1000:
            raise ToolError("会话待办已达上限")
        item = {"id": len(todos) + 1, "title": args["title"].strip(), "done": False}
        todos.append(item)
    else:
        if "id" not in args or args["id"] > len(todos):
            raise ToolError("当前会话没有这个待办 ID")
        item = todos[args["id"] - 1]
        item["done"] = True
    return {"item": item}


def default_registry():
    """创建并注册计算、离线搜索和当前会话待办三个工具。"""
    registry = Registry()
    registry.register(Tool(
        "calculator", "简单的算术运算，例如2+3*4",
        {"expression": {"type": "string", "maxLength": 180}}, ("expression",), calculator,
    ))
    registry.register(Tool(
        "search", "查询离线样例，例如天气、周报模板和 SQLite。非实时数据。",
        {"query": {"type": "string", "maxLength": 220}}, ("query",), search,
    ))
    registry.register(Tool(
        "todo", "管理本会话待办。add 需 title，complete 需 id，list 可给 offset 翻页。",
        {
            "action": {"type": "string", "enum": ["list", "add", "complete"]},
            "title": {"type": "string", "maxLength": 100},
            "id": {"type": "integer", "minimum": 1, "maximum": 10**9},
            "offset": {"type": "integer", "minimum": 0, "maximum": 10**9},
        },
        ("action",), todo,
    ))
    return registry

