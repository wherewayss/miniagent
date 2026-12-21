"""Command-line entry point for local conversations."""

import argparse
import logging
import sqlite3
import sys

from .model import ChatAPI, DemoModel, ModelError
from .runtime import Agent, TurnError
from .store import SessionConflict, Store, encode
from .tools import default_registry


ERRORS = (ValueError, ModelError, SessionConflict, TurnError, sqlite3.Error)


def parser():
    """定义终端命令、参数以及每个子命令的帮助文本。"""
    command = argparse.ArgumentParser(description="最小 Agent Harness")
    command.add_argument("--db", default="agent.sqlite3", help="指定本地 SQLite 文件")
    command.add_argument("--user", default="local", help="本地用户标识")
    command.add_argument("--live", action="store_true", help="从项目根目录的 .env 或系统环境变量读取模型配置")
    command.add_argument("--verbose", action="store_true", help="输出运行中的工具 trace")
    sub = command.add_subparsers(dest="action", required=True)
    sub.add_parser("new", help="创建会话并输出 ID")
    sub.add_parser("list", help="列出当前用户的会话")
    for name, help_text in (
        ("ask", "向会话发送一条消息"), ("chat", "继续会话"), ("trace", "查会话工具记录")
    ):
        child = sub.add_parser(name, help=help_text)
        child.add_argument("session")
        if name == "ask":
            child.add_argument("message")
    return command


def main():
    """读取命令行参数，打开会话数据库，并执行创建、对话或查看轨迹。"""
    args = parser().parse_args()
    if args.verbose:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if not args.user.strip() or len(args.user) > 100:
            raise ValueError("本地用户标识须为 1 到 100 个字符")
        store = Store(args.db)
        if args.action == "new":
            print(store.create(args.user))
        elif args.action == "list":
            for session, turns in store.list(args.user):
                print(f"{session}\t{turns}")
        elif args.action == "trace":
            for turn in store.history(args.user, args.session):
                print(encode({"turn": turn["turn"], "trace": turn["trace"]}))
        else:
            model = ChatAPI.from_env() if args.live else DemoModel()
            agent = Agent(store, model, default_registry())
            if args.action == "ask":
                print(agent.run(args.user, args.session, args.message))
            else:
                for turn in store.history(args.user, args.session):
                    print(f"你> {turn['messages'][0]['content']}")
                    print(f"Agent> {turn['messages'][-1]['content']}")
                print("输入 /exit 退出，会话自动保存在本地。")
                while True:
                    try:
                        message = input("你> ").strip()
                        if message == "/exit":
                            break
                        if message:
                            print("Agent>", agent.run(args.user, args.session, message))
                    except ERRORS as exc:
                        print(f"错误：{exc}", file=sys.stderr)
    except ERRORS as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

