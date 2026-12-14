#!/usr/bin/env python3
"""Create the first system administrator interactively.

Usage: uv run python scripts/create_admin.py
"""

import asyncio
import getpass
import re
import sys

from sqlalchemy import select

# Add project root to path
sys.path.insert(0, ".")

from app.core.config import settings
from app.core.security import hash_password
from app.db.models.user import User
from app.db.session import async_session


async def create_admin() -> None:
    print("══════════════════════════════════════════")
    print("  Cedar · 创建系统管理员")
    print("══════════════════════════════════════════")
    print()

    # Get username
    while True:
        username = input("用户名 (字母、数字、.、_、-): ").strip().lower()
        if not username:
            print("用户名不能为空。")
            continue
        if not re.match(r"^[a-zA-Z0-9._-]+$", username):
            print("用户名只能包含字母、数字、.、_、-")
            continue
        break

    # Get display name
    while True:
        display_name = input("显示名称: ").strip()
        if not display_name:
            print("显示名称不能为空。")
            continue
        break

    # Get password
    while True:
        password = getpass.getpass("密码 (至少 12 位): ")
        if len(password) < settings.auth_password_min_length:
            print(f"密码至少需要 {settings.auth_password_min_length} 位。")
            continue
        confirm = getpass.getpass("确认密码: ")
        if password != confirm:
            print("两次密码不一致。")
            continue
        break

    async with async_session() as db:
        # Check existing
        result = await db.execute(select(User).where(User.username == username))
        if result.scalar_one_or_none():
            print(f"\n错误：用户名 '{username}' 已存在。")
            sys.exit(1)

        user = User(
            username=username,
            display_name=display_name,
            password_hash=hash_password(password),
            is_system_admin=True,
            status="active",
        )
        db.add(user)
        await db.commit()

        print(f"\n✓ 系统管理员 '{username}' 创建成功！")
        print(f"  User ID: {user.id}")
        print()
        print("现在可以启动应用并使用此账户登录。")


if __name__ == "__main__":
    asyncio.run(create_admin())
