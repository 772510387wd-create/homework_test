from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from app.agent import HelpdeskAgent
from app.env_loader import load_dotenv_file
from app.tools import MockTools


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run IT Helpdesk Agent CLI")
    parser.add_argument("--user", default="u_001", help="User ID from data/user_directory.json")
    parser.add_argument(
        "--model",
        default=None,
        help="OpenAI model name, e.g. gpt-4o. Defaults to OPENAI_MODEL or gpt-4o.",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="OpenAI API key. Defaults to OPENAI_API_KEY env var.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    root = Path(__file__).resolve().parent.parent
    load_dotenv_file(root / ".env")
    tools = MockTools(root / "data")
    try:
        agent = HelpdeskAgent(tools, model=args.model, api_key=args.api_key)
    except RuntimeError as exc:
        print(f"启动失败: {exc}")
        print("请先配置 OPENAI_API_KEY，再重试。")
        sys.exit(1)

    session = agent.start_session(args.user)

    print("IT Helpdesk Agent 已启动。输入 /quit 退出。")
    print(f"当前用户: {args.user}")
    print(f"模型: {agent.model}")
    if session.trace_log_path:
        print(f"日志: {session.trace_log_path}")

    while True:
        user_input = input("你> ").strip()
        if not user_input:
            continue
        if user_input in {"/quit", "/exit"}:
            print("会话结束。")
            break

        result = agent.handle_turn(session, user_input)
        print(f"Agent> {result.text}")
        print(f"状态: {result.status} | 置信度: {result.confidence:.2f}")
        if result.escalation_packet:
            print("升级包摘要:")
            print(json.dumps(result.escalation_packet, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
