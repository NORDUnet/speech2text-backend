import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from auth import oidc
from auth.oidc import (
    MissingRealmError,
    MissingUsernameError,
    UsernameTakenLoginError,
    identity_from_token,
    user_from_token,
)
from db import user as db
from db.models import User
from db.user import UsernameTakenError


def token(**claims):
    return {"sub": "sub-1", "iss": "https://kc/realms/swamid", **claims}


class IdentityFromToken(unittest.TestCase):
    def test_missing_or_blank_username_is_refused(self):
        for claims in ({}, {"preferred_username": None}, {"preferred_username": ""}, {"preferred_username": "  "}):
            with self.subTest(claims=claims), self.assertRaises(MissingUsernameError) as raised:
                identity_from_token(token(**claims, email="stu@viauc.dk"))
            self.assertEqual(raised.exception.status_code, 403)

    def test_realm_claim_wins_over_username_domain(self):
        # A VIA student after the SATOSA change: ePPN username, mapped schac.
        self.assertEqual(
            identity_from_token(token(preferred_username="stu146140@viauc.dk", realm="via.dk")),
            ("stu146140@viauc.dk", "via.dk"),
        )

    def test_without_realm_claim_the_username_domain_is_used(self):
        self.assertEqual(
            identity_from_token(token(preferred_username="a@aarch.dk")),
            ("a@aarch.dk", "aarch.dk"),
        )

    def test_no_realm_claim_and_no_domain_is_refused(self):
        for claims in (
            {"preferred_username": "abc123"},
            {"preferred_username": "abc123@"},
            {"preferred_username": "abc123", "realm": ""},
            {"preferred_username": "abc123", "realm": "  "},
        ):
            with self.subTest(claims=claims), self.assertRaises(MissingRealmError) as raised:
                identity_from_token(token(**claims))
            self.assertEqual(raised.exception.status_code, 403)

    def test_refusals_are_logged_as_errors_for_glitchtip(self):
        for claims, error in (
            ({"preferred_username": ""}, MissingUsernameError),
            ({"preferred_username": "abc123"}, MissingRealmError),
        ):
            with self.subTest(claims=claims), patch.object(oidc, "log") as log:
                with self.assertRaises(error):
                    identity_from_token(token(**claims))
                log.error.assert_called_once()
                self.assertIn("login refused", log.error.call_args.args[0])


class VerifyUser(unittest.IsolatedAsyncioTestCase):
    async def test_api_call_without_username_is_refused_before_user_create(self):
        request = SimpleNamespace(headers={"Authorization": "Bearer abc"})
        with patch.object(oidc, "verify_token", AsyncMock(return_value=token(preferred_username="", realm="via.dk"))), \
             patch.object(oidc, "user_create", AsyncMock()) as create:
            with self.assertRaises(MissingUsernameError):
                await oidc.verify_user(request)
        create.assert_not_called()


class UserCreate(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(User.__table__.create)
        factory = async_sessionmaker(self.engine, expire_on_commit=False)

        @asynccontextmanager
        async def session():
            async with factory() as s:
                yield s
                await s.commit()

        self.patch = patch.object(db, "get_async_session", session)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        await self.engine.dispose()

    async def test_empty_username_is_refused_and_nothing_is_created(self):
        for username in ("", "  ", None):
            with self.subTest(username=username), self.assertRaises(ValueError):
                await db.user_create(username=username, realm="via.dk", user_id="sub-1")
        # The second user without a username would otherwise have matched the first.
        with self.assertRaises(ValueError):
            await db.user_create(username="", realm="via.dk", user_id="sub-2")
        async with db.get_async_session() as session:
            self.assertEqual((await session.execute(User.__table__.select())).all(), [])

    async def users(self):
        async with db.get_async_session() as session:
            rows = (await session.execute(User.__table__.select())).all()
        return sorted((r.user_id, r.username, r.realm) for r in rows)

    async def test_new_sub_with_a_taken_username_is_refused(self):
        await db.user_create(username="x@uni.dk", realm="uni.dk", user_id="sub-a")
        with self.assertRaises(UsernameTakenError) as raised:
            await db.user_create(username="x@uni.dk", realm="uni.dk", user_id="sub-b")
        self.assertEqual(raised.exception.owner_user_id, "sub-a")
        # Nothing created, and the owner's row is untouched.
        self.assertEqual(await self.users(), [("sub-a", "x@uni.dk", "uni.dk")])

    async def test_known_sub_is_found_even_if_the_username_changed(self):
        await db.user_create(username="sfn@nordu.net", realm="nordu.net", user_id="sub-a")
        again = await db.user_create(username="maptest@nordu.net", realm="nordu.net", user_id="sub-a")
        self.assertFalse(again["created"])
        self.assertEqual(await self.users(), [("sub-a", "sfn@nordu.net", "nordu.net")])

    async def test_login_with_a_taken_username_is_refused_and_logged_as_error(self):
        await db.user_create(username="x@uni.dk", realm="uni.dk", user_id="sub-a")
        with patch.object(oidc, "log") as log, self.assertRaises(UsernameTakenLoginError) as raised:
            await user_from_token(token(sub="sub-b", preferred_username="x@uni.dk", realm="uni.dk"))
        self.assertEqual(raised.exception.status_code, 403)
        log.error.assert_called_once()
        self.assertIn("owner_user_id='sub-a'", log.error.call_args.args[0])

    async def test_user_id_is_unique_in_the_database(self):
        await db.user_create(username="a@uni.dk", realm="uni.dk", user_id="sub-a")
        with self.assertRaises(Exception):
            async with db.get_async_session() as session:
                session.add(User(username="b@uni.dk", realm="uni.dk", user_id="sub-a", transcribed_seconds=0))

    async def test_normal_login_is_unchanged(self):
        first = await db.user_create(username="a@via.dk", realm="via.dk", user_id="sub-1", email="a@via.dk")
        again = await db.user_create(username="a@via.dk", realm="via.dk", user_id="sub-1", email="a@via.dk")
        other = await db.user_create(username="stu146140@viauc.dk", realm="via.dk", user_id="sub-2")
        self.assertTrue(first["created"])
        self.assertFalse(again["created"])
        self.assertEqual(again["user_id"], "sub-1")
        self.assertEqual((other["user_id"], other["username"], other["realm"]), ("sub-2", "stu146140@viauc.dk", "via.dk"))


if __name__ == "__main__":
    unittest.main()
