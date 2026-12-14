#!/usr/bin/env python3
"""Create a local user from the command line.

Usage: uv run python scripts/create_user.py [--admin]
"""

import argparse
import asyncio
import getpass
import re
import sys

from sqlalchemy import select

sys.path.insert(0, ".")

from app.core.config import settings
from app.core.security import hash_password
from app.db.models.user import User
from app.db.session import async_session


async def create_user(
    username: str,
    display_name: str,
    password: str,
    is_admin: bool = False,
) -> None:
    async with async_session() as db:
        result = await db.execute(select(User).where(User.username == username))
        if result.scalar_one_or_none():
            print(f"错误：用户名 '{username}' 已存在。", file=sys.stderr)
            sys.exit(1)

        user = User(
            username=username,
            display_name=display_name,
            password_hash=hash_password(password),
            is_system_admin=is_admin,
            status="active",
        )
        db.add(user)
        await db.commit()
        print(f"用户 '{username}' 创建成功 (ID: {user.id})")


def main() -> None:
    parser = argparse.ArgumentParser(description="创建 Cedar 本地用户")
    parser.add_argument("--admin", action="store_true", help="设为系统管理员")
    args = parser.parse_args()

    while True:
        username = input("用户名: ").strip().lower()
        if not re.match(r"^[a-zA-Z0-9._-]+$", username):
            print("用户名只能包含字母、数字、.、_、-")
            continue
        break

    while True:
        display_name = input("显示名称: ").strip()
        if display_name:
            break

    while True:
        password = getpass.getpass("密码: ")
        if len(password) >= settings.auth_password_min_length:
            break
        print(f"密码至少 {settings.auth_password_min_length} 位。")

    asyncio.run(create_user(username, display_name, password, args.admin))


if __name__ == "__main__":
    main()
