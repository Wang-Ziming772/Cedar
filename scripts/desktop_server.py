"""Run the owned desktop API with a private, file-based shutdown signal."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import uvicorn


async def _has_active_work() -> bool:
    from sqlalchemy import select

    from app.core.config import settings
    from app.db.models.agent_run import AgentRun
    from app.db.models.background_job import BackgroundJob
    from app.db.models.verification import VerificationRun
    from app.db.session import async_session

    active_models = [AgentRun, BackgroundJob]
    if settings.writable_verification_partitions != frozenset():
        active_models.append(VerificationRun)
    async with async_session() as db:
        for model in active_models:
            statement = select(model.id).where(model.status.in_(("queued", "running")))
            if await db.scalar(statement.limit(1)) is not None:
                return True
    return False


class DesktopServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, stop_request: Path) -> None:
        super().__init__(config)
        self.stop_request = stop_request

    async def on_tick(self, counter: int) -> bool:
        if counter % 10 == 0 and self.stop_request.is_file():
            try:
                request_id = self.stop_request.read_text(encoding="ascii")
                self.stop_request.unlink()
                if re.fullmatch(r"[0-9a-f]{32}", request_id):
                    response = self.stop_request.with_suffix(f".{request_id}.result")
                    try:
                        status = "busy" if await _has_active_work() else "stopping"
                    except Exception:
                        status = "unavailable"
                    response.write_text(status, encoding="ascii")
                    if status == "stopping":
                        self.should_exit = True
            except (OSError, UnicodeError):
                pass
        return await super().on_tick(counter)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("app")
    parser.add_argument("--app-dir", type=Path, required=True)
    parser.add_argument("--profile-root", type=Path, required=True)
    parser.add_argument("--host", choices=["127.0.0.1"], required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--owner-id", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{32}", args.owner_id):
        parser.error("invalid Cedar desktop owner")
    sys.path.insert(0, str(args.app_dir))
    signal = args.profile_root / "data" / "runtime" / f"desktop-{args.owner_id}.stop"
    server = DesktopServer(
        uvicorn.Config(args.app, host=args.host, port=args.port),
        signal,
    )
    server.run()
    if not server.started:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
