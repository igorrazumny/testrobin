"""TestRobin Local Agent entry point.

Usage:
    python -m agent
    python -m agent --backend ws://host:8000/ws/agent --id my-agent
"""

import argparse
import logging
import sys

from agent.config import BACKEND_URL, AGENT_ID, LOG_LEVEL


def main():
    parser = argparse.ArgumentParser(
        prog="testrobin-agent",
        description="TestRobin Local Agent — vision-based test automation",
    )
    parser.add_argument(
        "--backend", default=BACKEND_URL,
        help=f"Backend WebSocket URL (default: {BACKEND_URL})",
    )
    parser.add_argument(
        "--id", default=AGENT_ID,
        help=f"Agent identifier (default: {AGENT_ID})",
    )
    parser.add_argument(
        "--log-level", default=LOG_LEVEL,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Log level",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    from agent.client import run_agent
    run_agent(backend_url=args.backend, agent_id=args.id)


if __name__ == "__main__":
    main()
