"""Rate limits behind the reverse proxy: PROD_SECURITY=true and X-Forwarded-For, as on the live server.

Caddy replaces any client-supplied X-Forwarded-For with the address it saw, so the last entry is the
client. ``NUM_PROXIES=1`` makes DRF count that entry, so a forged first entry buys nothing and two real
clients behind the same proxy address do not share a budget.
"""
from django.conf import settings

from .helpers import SecurityTestCase

LOGIN = "/users/auth/jwt/create"
PROXY = "172.18.0.5"  # the address of Caddy as gunicorn sees it


class ProxyThrottleTests(SecurityTestCase):
    def bad_login(self, forwarded_for):
        client = self.client_for(None, REMOTE_ADDR=PROXY, HTTP_X_FORWARDED_FOR=forwarded_for)
        return client.post(LOGIN, {"email": "x@a.test", "password": "nope-nope"}, format="json")

    def test_the_test_stack_runs_like_production(self):
        self.assertTrue(settings.PROD_SECURITY)
        self.assertEqual(settings.REST_FRAMEWORK["NUM_PROXIES"], 1)
        self.assertEqual(settings.SECURE_PROXY_SSL_HEADER, ("HTTP_X_FORWARDED_PROTO", "https"))

    def test_a_forged_first_entry_does_not_reset_the_budget(self):
        codes = [self.bad_login("10.0.0.%d, 203.0.113.7" % i).status_code for i in range(12)]
        self.assertEqual(codes[:10], [400] * 10)
        self.assertEqual(codes[10:], [429, 429])

    def test_two_clients_behind_the_proxy_have_separate_budgets(self):
        for _ in range(10):
            self.bad_login("203.0.113.7")
        self.assertEqual(self.bad_login("203.0.113.7").status_code, 429)
        self.assertEqual(self.bad_login("203.0.113.8").status_code, 400)

    def test_the_proxy_address_itself_is_not_the_client(self):
        # all clients arrive from the proxy's address; if that were counted, one attacker would lock
        # every user out
        for i in range(10):
            self.bad_login("203.0.113.%d" % (20 + i))
        self.assertEqual(self.bad_login("203.0.113.99").status_code, 400)

    def test_https_is_recognised_from_the_proxy_header(self):
        client = self.client_for(None, REMOTE_ADDR=PROXY, HTTP_X_FORWARDED_PROTO="https")
        response = client.get("/users/languages/fetch/")  # 401: needs login, but over "https"
        self.assertEqual(response.status_code, 401)
        self.assertTrue(response.wsgi_request.is_secure())
