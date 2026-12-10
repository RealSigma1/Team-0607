from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .access import CLIENT_GROUP, DISPATCHER_GROUP


class AccountTests(TestCase):
    password = "local-test-only"

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.customer = users.create_user("customer", password=cls.password)
        cls.customer.groups.add(Group.objects.create(name=CLIENT_GROUP))
        cls.operator = users.create_user("operator", password=cls.password)
        cls.operator.groups.add(Group.objects.create(name=DISPATCHER_GROUP))

    def sign_in(self, client, username, password):
        return client.post(reverse("login"), {"username": username, "password": password})

    def test_dispatcher_page_requires_explicit_role(self):
        url = reverse("dispatcher")
        self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.operator)
        self.assertContains(self.client.get(url), "Раздел диспетчера")

    def test_case_distinct_accounts_have_independent_login_limits(self):
        other = get_user_model().objects.create_user("CUSTOMER", password=self.password)
        other.groups.add(Group.objects.get(name=CLIENT_GROUP))
        for _ in range(5):
            self.assertEqual(self.sign_in(Client(), "customer", "wrong").status_code, 200)

        other_client = Client()
        self.assertRedirects(self.sign_in(other_client, "CUSTOMER", self.password), reverse("account"))
        self.assertEqual(other_client.session["_auth_user_id"], str(other.pk))
        blocked_client = Client()
        self.assertEqual(self.sign_in(blocked_client, "customer", self.password).status_code, 200)
        self.assertNotIn("_auth_user_id", blocked_client.session)

    def test_logout_requires_csrf_and_invalidates_the_server_session(self):
        client = Client(enforce_csrf_checks=True)
        login_url = reverse("login")
        client.get(login_url)
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        data = {"username": "customer", "password": self.password}
        self.assertEqual(client.post(login_url, data).status_code, 403)
        self.assertRedirects(client.post(login_url, data, HTTP_X_CSRFTOKEN=token), reverse("account"))
        old_session = client.cookies[settings.SESSION_COOKIE_NAME].value
        logout_url = reverse("logout")
        self.assertEqual(client.get(logout_url).status_code, 405)
        self.assertEqual(client.post(logout_url).status_code, 403)
        self.assertContains(client.get(reverse("account")), "customer")
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertRedirects(client.post(logout_url, HTTP_X_CSRFTOKEN=token), reverse("catalog"))
        replay = Client()
        replay.cookies[settings.SESSION_COOKIE_NAME] = old_session
        self.assertEqual(replay.get(reverse("account")).status_code, 302)
        self.assertRedirects(self.sign_in(replay, "customer", self.password), reverse("account"))
        self.assertNotEqual(replay.cookies[settings.SESSION_COOKIE_NAME].value, old_session)

    def test_login_limit_uses_original_window_and_applies_to_unknown_names(self):
        start = timezone.now()
        message = "Не удалось войти. Проверьте данные или попробуйте позже."
        with patch("fleet.accounts.timezone.now", return_value=start):
            with self.assertLogs("fleet.accounts", level="WARNING") as warnings:
                with self.captureOnCommitCallbacks(execute=True):
                    for _ in range(5):
                        self.assertContains(self.sign_in(Client(), "customer", "wrong"), message)
                        self.assertContains(self.sign_in(Client(), "unknown", "wrong"), message)
            self.assertEqual(warnings.output, ["WARNING:fleet.accounts:login_failure_threshold_reached"] * 2)

        with patch("fleet.accounts.timezone.now", return_value=start + timedelta(minutes=9)):
            with self.assertLogs("fleet.accounts", level="WARNING") as warnings:
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertContains(self.sign_in(Client(), "CUSTOMER", self.password), message)
                    self.assertContains(self.sign_in(Client(), "customer", self.password), message)
                    self.assertContains(self.sign_in(Client(), "unknown", "wrong"), message)
            self.assertEqual(warnings.output, ["WARNING:fleet.accounts:login_attempt_blocked"] * 2)
            self.assertRedirects(self.sign_in(Client(), "operator", self.password), reverse("account"))

        with patch("fleet.accounts.timezone.now", return_value=start + timedelta(minutes=10)):
            response = self.sign_in(Client(), "customer", self.password)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, reverse("account"))


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
class LoginConcurrencyTests(TransactionTestCase):
    def test_parallel_failures_share_a_single_limit(self):
        password = "local-test-only"
        get_user_model().objects.create_user("parallel", password=password)
        login_url = reverse("login")
        barrier = Barrier(5)

        def fail_login(_):
            try:
                barrier.wait(timeout=10)
                response = Client().post(login_url, {"username": "parallel", "password": "wrong"})
                return response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(list(pool.map(fail_login, range(5), timeout=30)), [200] * 5)
        client = Client()
        response = client.post(login_url, {"username": "parallel", "password": password})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, client.cookies)
