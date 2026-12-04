import unittest
from sitewatch_agent.rtsp_confirmation import direct_followup_delay, confirmation_delay

class RtspConfirmationTests(unittest.TestCase):
    def test_failed_rtsp(self):
        self.assertEqual(direct_followup_delay({}, {"checks":[{"type":"ping","ok":True},{"type":"rtsp","ok":False}]}),60)
    def test_ping_failure(self):
        self.assertIsNone(direct_followup_delay({}, {"checks":[{"type":"ping","ok":False},{"type":"rtsp","ok":False}]}))
    def test_skipped(self):
        self.assertEqual(direct_followup_delay({}, {"checks":[{"type":"rtsp","ok":True,"skipped":True}]}),60)
    def test_success(self):
        self.assertIsNone(direct_followup_delay({}, {"checks":[{"type":"rtsp","ok":True}]}))
    def test_disabled(self):
        self.assertIsNone(confirmation_delay({"rtspConfirmationEnabled":False}))
