"""No real subscriptions or one-off authorizations in the source distribution."""
import os
from unittest import TestCase
from unittest.mock import patch

from safex_reader import source, trial
from safex_reader.easicoin import Blocked
from safex_reader.protocol import ProtocolError


class LocalConfigTests(TestCase):
    def test_no_default_subscription(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(source._group_ids()[2])
        with patch.object(source, "GROUPS_CONFIGURED", False):
            with self.assertRaises(ProtocolError):
                source.Source.start(None)

    def test_requires_two_distinct_peer_ids(self):
        for b in ("", "channel:1", "user:2", "channel:0"):
            with self.subTest(b=b), patch.dict(os.environ, {
                "SAFEW_GROUP_A": "channel:1", "SAFEW_GROUP_B": b
            }):
                with self.assertRaises(ValueError):
                    source._group_ids()
        with patch.dict(os.environ, {"SAFEW_GROUP_A": "channel:1", "SAFEW_GROUP_B": "channel:2"}):
            self.assertEqual(source._group_ids(), ("channel:1", "channel:2", True))

    def test_manual_order_not_preapproved(self):
        self.assertIsNone(trial.APPROVAL)
        with self.assertRaises(Blocked):
            trial.Trial().trial_preview(None)
