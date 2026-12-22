"""Exercise dispatch, including the default when the test server is not in use."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

from api import routes


class LocalTestRoutes(unittest.TestCase):
    def get(self, path, flag=None, peer="127.0.0.1"):
        handler = SimpleNamespace(client_address=(peer, 12345), headers={})
        with patch.dict(os.environ), patch.object(routes, "j") as reply:
            if flag is None:
                os.environ.pop("HERMES_WEBUI_TEST_ROUTES", None)
            else:
                os.environ["HERMES_WEBUI_TEST_ROUTES"] = flag
            routes.handle_get(handler, urlparse(path))
            reply.assert_called_once()
            return reply.call_args.kwargs.get("status", 200), reply.call_args.args[1]

    def test_injection_requires_explicit_opt_in_and_loopback(self):
        for kind, submit in (("approval", "submit_pending"), ("clarify", "submit_clarify_pending")):
            path = f"/api/{kind}/inject_test?session_id=fixture&command=example"
            with self.subTest(kind=kind), patch.object(routes, submit) as pending:
                for flag in (None, "", "0", "true", " 1"):
                    self.assertEqual(self.get(path, flag), (404, {"error": "not found"}))
                self.assertEqual(self.get(path, "1", "192.0.2.5")[0], 404)
                pending.assert_not_called()
                self.assertEqual(self.get(path, "1"), (200, {"ok": True, "session_id": "fixture"}))
                pending.assert_called_once()

    def test_simulation_requires_explicit_opt_in_and_loopback(self):
        path = "/api/updates/check"
        simulated = path + "?simulate=1"
        with patch.object(routes, "load_settings", return_value={}), \
                patch("api.updates.cached_update_status", return_value={"behind": 0}) as check:
            for flag in (None, "", "0", "true", " 1"):
                self.assertEqual(self.get(simulated, flag)[0], 404)
            self.assertEqual(self.get(simulated, "1", "192.0.2.5")[0], 404)
            status, payload = self.get(simulated, "1")
            self.assertEqual(status, 200)
            self.assertEqual(payload["webui"]["behind"], 3)
            check.assert_not_called()
            self.assertEqual(self.get(path), (200, {"behind": 0}))
            check.assert_called_once_with(include_agent=True)
