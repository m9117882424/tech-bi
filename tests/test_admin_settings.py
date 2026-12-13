"""Check the shared admin dependency without a live database or external API."""
import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.security import HTTPBasicCredentials


class AdminSettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Use a temporary process configuration even if a developer has a local .env.
        with patch.dict(os.environ, {"DATABASE_URL": "sqlite:///:memory:"}, clear=True):
            from app.routers import admin, wialon_admin

        cls.admin = admin
        cls.wialon_admin = wialon_admin

    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def check(self, user, password):
        return self.admin.require_admin(
            HTTPBasicCredentials(username=user, password=password)
        )

    def denied(self, user, password):
        with self.assertRaises(HTTPException) as cm:
            self.check(user, password)
        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual(cm.exception.headers["WWW-Authenticate"], "Basic")

    def test_missing_configuration(self):
        self.denied("operator", "sample")
        self.denied("", "")

    def test_empty_or_partial_configuration(self):
        for user, password in [("operator", ""), ("", "sample"), (" ", "sample"),
                               ("operator", "   "), (" ", "  ")]:
            with self.subTest(blank_user=not user.strip(), blank_password=not password.strip()):
                os.environ.update(ADMIN_USERNAME=user, ADMIN_PASSWORD=password)
                self.denied(user, password)

    def test_configured_user(self):
        os.environ.update(ADMIN_USERNAME="operator", ADMIN_PASSWORD="sample")
        self.assertTrue(self.check("operator", "sample"))
        self.denied("operator", "other")
        self.denied("other", "sample")
        self.denied("OPERATOR", "sample")

    def test_password_is_not_trimmed(self):
        os.environ.update(ADMIN_USERNAME="operator", ADMIN_PASSWORD=" sample ")
        self.assertTrue(self.check("operator", " sample "))
        self.denied("operator", "sample")

    def test_removing_one_setting_closes_access(self):
        os.environ.update(ADMIN_USERNAME="operator", ADMIN_PASSWORD="sample")
        self.assertTrue(self.check("operator", "sample"))
        del os.environ["ADMIN_PASSWORD"]
        self.denied("operator", "sample")

    def test_both_routers_use_the_same_guard(self):
        for router in (self.admin.router, self.wialon_admin.router):
            self.assertTrue(router.routes)
            for route in router.routes:
                with self.subTest(route=route.name):
                    self.assertIn(
                        self.admin.require_admin,
                        [d.call for d in route.dependant.dependencies],
                    )
