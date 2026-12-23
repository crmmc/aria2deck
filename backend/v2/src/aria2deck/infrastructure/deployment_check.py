from __future__ import annotations

import asyncio

from ..domain.errors import DomainError, ErrorCode
from .aria2_submission import Aria2SubmissionClient
from .config import Settings
from .security import CredentialManager
from .sqlite.engine import SQLiteDatabase
from .sqlite.read_session import SQLiteReadSession
from .sqlite.repositories.accounts import AccountRepository
from .sqlite.repositories.settings import SettingsRepository


async def check_deployment(config: Settings) -> str:
    credentials = CredentialManager(pepper=config.credential_pepper, debug=config.debug)
    database = SQLiteDatabase(config.database_path)
    delivery = "existing"
    try:
        async with SQLiteReadSession(database) as session:
            settings = await SettingsRepository(session.connection, credentials).get_settings()
            if config.initial_admin_password:
                admin = await AccountRepository(session.connection).find_user_by_username("admin")
                if admin and admin.is_admin and admin.is_initial_password:
                    digest = credentials.derive_password_hash(
                        username="admin", password=config.initial_admin_password
                    )
                    if credentials.verify_password(digest, admin.password_hash):
                        delivery = "verified"
    finally:
        await database.close()
    client = Aria2SubmissionClient(
        settings=lambda: settings,
        credentials=credentials,
        internal_base_url=config.internal_base_url,
        download_directory=config.download_directory,
        timeout_seconds=5,
    )
    try:
        await client.version()
        return f"{delivery} ok"
    except DomainError as error:
        status = "rejected" if error.code is ErrorCode.INVALID_CREDENTIALS else "offline"
        return f"{delivery} {status}"
    finally:
        await client.close()


if __name__ == "__main__":
    print(asyncio.run(check_deployment(Settings.from_env())))
