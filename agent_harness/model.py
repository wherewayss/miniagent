"""Non-streaming model adapter and a deterministic offline demo."""

import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from .store import encode


class ModelError(RuntimeError):
    """表示模型服务不可用，或模型回复无法按协议处理。"""
    pass


class NoRedirect(HTTPRedirectHandler):
    """禁止模型请求跟随重定向，避免授权头被发送到其他地址。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """返回空值，让 HTTP 客户端把重定向响应当作错误处理。"""
        return None


class ChatAPI:
    """把 Agent 的消息和工具定义发给支持 Chat Completions 的模型服务。"""
    def __init__(self, base, model, key="", timeout=30, provider=None):
        """校验接口地址与模型名，确定服务商和请求超时。"""
        url = urlsplit(base)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        if not url.hostname or not (url.scheme == "https" or (local and url.scheme == "http")):
            raise ValueError("模型地址须使用 HTTPS，本地回环可使用 HTTP")
        if url.username or url.password or url.query or url.fragment or not model.strip():
            raise ValueError("请提供无凭据的 API base URL 和模型名")
        known_hosts = {"api.deepseek.com": "deepseek", "api.openai.com": "openai"}
        self.provider = provider or known_hosts.get(url.hostname, "compatible")
        if self.provider not in {"deepseek", "openai", "compatible"}:
            raise ValueError("AGENT_PROVIDER 须为 deepseek、openai 或 compatible")
        self.endpoint = base.rstrip("/") + "/chat/completions"
        self.model = model
        self.key = key
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())

    @classmethod
    def from_env(cls):
        """读取项目根目录的 .env，同名系统环境变量优先。"""
        path = Path(__file__).resolve().parents[1] / ".env"
        defaults = {}
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except FileNotFoundError:
            lines = []
        except OSError as exc:
            raise ValueError("无法读取项目根目录的 .env") from exc

        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, separator, value = line.partition("=")
            if not separator or not name.strip().startswith("AGENT_"):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            defaults[name.strip()] = value

        base = os.getenv("AGENT_API_BASE", defaults.get("AGENT_API_BASE", ""))
        # 切换接口地址时，避免把文件里的密钥发给另一个服务商。
        if base.rstrip("/") != defaults.get("AGENT_API_BASE", "").rstrip("/"):
            defaults.pop("AGENT_API_KEY", None)
            defaults.pop("AGENT_PROVIDER", None)
        return cls(
            base,
            os.getenv("AGENT_MODEL", defaults.get("AGENT_MODEL", "")),
            os.getenv("AGENT_API_KEY", defaults.get("AGENT_API_KEY", "")),
            provider=os.getenv("AGENT_PROVIDER", defaults.get("AGENT_PROVIDER")),
        )

    def reply(self, messages, schemas):
        """发送一次模型请求，校验结束原因，并返回助手消息。"""
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        payload = {
            "model": self.model, "messages": messages, "tools": schemas,
            "tool_choice": "auto", "stream": False,
        }
        if self.provider == "openai":
            payload["max_completion_tokens"] = 900
        else:
            payload["max_tokens"] = 900
        if self.provider == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        request = Request(self.endpoint, method="POST", headers=headers,
                          data=encode(payload).encode("utf-8"))
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(256 * 1024 + 1)
        except HTTPError as exc:
            exc.close()
            raise ModelError(f"模型服务返回 HTTP {exc.code}") from None
        except (URLError, OSError) as exc:
            raise ModelError("模型服务连接失败或超时") from exc
        if len(raw) > 256 * 1024:
            raise ModelError("模型响应过大")
        try:
            choice = json.loads(raw)["choices"][0]
            message, reason = choice["message"], choice["finish_reason"]
        except (ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
            raise ModelError("无法解析模型响应") from exc
        if reason not in ("stop", "tool_calls"):
            raise ModelError("模型未正常完成，可能达到输出限制")
        if not isinstance(message, dict) or bool(message.get("tool_calls")) != (reason == "tool_calls"):
            raise ModelError("模型的停止原因与调用数据不一致")
        return message


def tool_reply(name, **args):
    """构造一条带唯一调用 ID 的工具调用消息，供离线模型和测试使用。"""
    return {"content": None, "tool_calls": [{
        "id": "call_" + uuid4().hex, "type": "function",
        "function": {"name": name, "arguments": encode(args)},
    }]}


class DemoModel:
    """用固定规则模拟模型决策，方便离线验证对话和工具循环。"""
    def reply(self, messages, _schemas):
        """根据当前输入及会话历史决定直接回复或调用一个工具。"""
        index = max(i for i, message in enumerate(messages) if message["role"] == "user")
        text = messages[index]["content"].strip()
        if messages[index + 1:]:
            return self.after_tool(text, json.loads(messages[-1]["content"]))
        if re.match(r"^(查看|列出|有哪些|我的).*待办", text) or text == "待办":
            return tool_reply("todo", action="list")
        complete = re.fullmatch(r"完成(?:待办)?\s*([0-9]{1,10})", text)
        if complete:
            return tool_reply("todo", action="complete", id=int(complete[1]))
        if "天气" in text and "记待办" in text:
            return tool_reply("search", query=text[:220])
        add = re.match(r"^(?:添加待办|记待办)[：:\s]*(.+)$", text)
        if add:
            return tool_reply("todo", action="add", title=add[1])
        calc = re.match(r"^计算[：:\s]*(.+)$", text)
        if calc or re.fullmatch(r"[0-9.()+*/%×÷（）−\s-]+", text):
            return tool_reply("calculator", expression=calc[1] if calc else text)
        follow = re.fullmatch(r"再\s*(乘以|除以|加上?|减去?)\s*(\d+(?:\.\d+)?)", text)
        if follow:
            for previous in reversed(messages[:index]):
                if previous["role"] == "tool":
                    data = json.loads(previous["content"])
                    if data.get("ok") and "value" in data["data"]:
                        op = {"乘": "*", "除": "/", "加": "+", "减": "-"}[follow[1][0]]
                        return tool_reply("calculator", expression=f"({data['data']['value']}){op}{follow[2]}")
            return {"content": "请告诉我要接着计算的数字。"}
        if "天气" in text or text.startswith(("搜索", "查一下")):
            return tool_reply("search", query=text[:220])
        if "我叫什么" in text or "我的名字" in text:
            for previous in reversed(messages[:index]):
                if previous["role"] in {"user", "assistant"}:
                    names = re.findall(
                        r"^(?:\[轮次 \d+\] )?(?:用户 )?我叫(?!什么)([^，。？！,?!\s]{1,20})",
                        previous.get("content") or "", re.MULTILINE,
                    )
                    if names:
                        return {"content": f"你之前说你叫{names[-1]}。"}
            return {"content": "当前会话没有找到你的名字。"}
        if text.startswith("我叫"):
            return {"content": f"你好，{text[2:].strip('。！ ')}。我记住了。"}
        if text in {"你好", "你好！", "hi", "hello"}:
            return {"content": "你好，有什么可以帮你？"}
        return {"content": "离线演示支持记名字和追问、算式、天气样例，以及添加、查看和完成待办。"}

    def after_tool(self, text, result):
        """把工具结果转成用户回复，或继续发起下一步待办调用。"""
        if not result.get("ok"):
            return {"content": f"工具执行失败：{result['error']}。"}
        data = result["data"]
        if "value" in data:
            return {"content": f"计算结果是 {data['value']}。"}
        if "hits" in data:
            if not data["hits"]:
                return {"content": "离线样例中没有找到相关结果。"}
            hit = data["hits"][0]
            if "记待办" in text:
                return tool_reply("todo", action="add", title=f"{hit['title']} · {hit['snippet']}")
            return {"content": f"{hit['title']}：{hit['snippet']}（离线示例）"}
        if "item" in data:
            item = data["item"]
            action = "已完成" if item["done"] else "已添加"
            return {"content": f"{action}待办 #{item['id']}：{item['title']}"}
        items = "；".join(
            f"#{item['id']} {'已完成' if item['done'] else '未完成'} {item['title']}"
            for item in data["items"]
        )
        suffix = f"（共 {data['total']} 项，显示前 {len(data['items'])} 项）" if data["next_offset"] else ""
        return {"content": items + suffix if items else "当前会话没有待办。"}

