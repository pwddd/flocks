"""Create the first local administrator via an interactive container console."""

import asyncio
from getpass import getpass

from flocks.auth.service import AuthService


async def main():
    if await AuthService.has_users():
        raise SystemExit("An account already exists.")
    username = input("Admin username: ").strip()
    password = getpass("Password: ")
    if not password or getpass("Repeat password: ") != password:
        raise SystemExit("Passwords missing or different.")
    await AuthService.bootstrap_admin(username, password)
    print("Administrator created.")


if __name__ == "__main__":
    asyncio.run(main())
