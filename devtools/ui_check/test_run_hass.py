"""Check the synthetic HTTP boundary used by both developer tools."""

import unittest
from importlib.util import find_spec


@unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant")
class PlaceholderSessionTest(unittest.TestCase):
    def test_validation_session_detaches(self) -> None:
        from run_hass import _placeholder_session

        session = _placeholder_session(None, auto_cleanup=False)
        self.assertIsNone(session.detach())
