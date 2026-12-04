import unittest
from sitewatch_agent.rtsp_confirmation import confirmation_delay
class RtspConfirmationTests(unittest.TestCase):
    def test_default(self):
        self.assertEqual(confirmation_delay({}),60)
    def test_minimum(self):
        self.assertEqual(confirmation_delay({"rtspConfirmationDelaySeconds":1}),5)
    def test_longer_delay(self):
        self.assertEqual(confirmation_delay({"rtspConfirmationDelaySeconds":120}),120)
    def test_disabled(self):
        self.assertIsNone(confirmation_delay({"rtspConfirmationEnabled":False}))
    def test_server_delay_overrides_stale_configuration(self):
        self.assertEqual(confirmation_delay({"rtspConfirmationEnabled":False},15),15)
    def test_maximum(self):
        self.assertEqual(confirmation_delay({},999),600)
    def test_invalid(self):
        self.assertEqual(confirmation_delay({},"bad"),60)
