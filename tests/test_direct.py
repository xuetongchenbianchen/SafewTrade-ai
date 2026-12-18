import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import unittest

from safex_reader.direct import DirectBridge,normalize,peer
from safex_reader.handshake import Agreement
from safex_reader.protocol import ProtocolError
from safex_reader.session import load_session,save_session


class DirectTests(unittest.TestCase):
    def test_publisher_identity_is_only_preserved_from_actual_channel_post_flag(self):
        message={'_':'message','peer_id':{'_':'peerChannel','channel_id':10},'id':1,'date':1700000000,'message':'test'}
        self.assertNotIn('publisher_id',normalize(message,'1'))
        self.assertEqual(normalize(dict(message,post=True),'1')['publisher_id'],'channel:10')
        self.assertNotIn('publisher_id',normalize(dict(message,post=True,from_id={'_':'peerUser','user_id':2}),'1'))

    def test_normalize_preserves_actual_scope_ids_and_message_body(self):
        value={"_":"message","peer_id":{"_":"peerChannel","channel_id":9007199254740993},"id":17,
            "from_id":{"_":"peerUser","user_id":9007199254740995},"date":1700000000,
            "message":"BTC 做多\n止损：明确值","edit_date":1700000010,
            "reply_to":{"reply_to_msg_id":16},"media":{"_":"messageMediaPhoto"}}
        event=normalize(value,"9007199254740997",origin="live",hint="edit")
        self.assertEqual(event["peer_id"],"channel:9007199254740993")
        self.assertEqual(event["sender_id"],"user:9007199254740995")
        self.assertEqual(event["text"],value["message"])
        self.assertEqual(event["reply_to_id"],"16")
        self.assertEqual(event["edited_at"],1700000010)

    def test_private_and_local_pending_messages_are_not_group_events(self):
        base={"_":"message","id":1,"date":1700000000,"message":"private", "peer_id":{"_":"peerUser","user_id":2}}
        self.assertIsNone(normalize(base,"1"))
        self.assertIsNone(normalize({**base,"id":-1,"peer_id":{"_":"peerChat","chat_id":2}},"1"))
        self.assertIsNone(normalize({"_":"messageEmpty","id":1},"1"))

    def bridge(self):
        value=DirectBridge.__new__(DirectBridge)
        value.selected={"channel:10"};value.sequence=0;value.stream="synthetic"
        value.session=type("Session",(),{"account_id":"1"})()
        self.received=[];value.callback=self.received.append
        return value

    def test_live_scope_filtering_sequence_edit_and_delete(self):
        bridge=self.bridge()
        def message(channel=10):return {"_":"message","id":17,"date":1700000000,"message":"text","peer_id":{"_":"peerChannel","channel_id":channel}}
        bridge.process_update({"_":"updateNewChannelMessage","message":message(11)})
        self.assertFalse(self.received)
        bridge.process_update({"_":"updateEditChannelMessage","message":message()})
        bridge.process_update({"_":"updateDeleteChannelMessages","channel_id":10,"messages":[17]})
        self.assertEqual([v["payload"]["seq"] for v in self.received],[1,2])
        self.assertEqual(self.received[0]["payload"]["event"]["change_hint"],"edit")
        self.assertEqual(self.received[1]["payload"]["event"]["event_kind"],"message_delete")

    def test_server_gap_is_reported_without_manufacturing_messages(self):
        bridge=self.bridge();bridge.process_update({"_":"updatesTooLong"})
        self.assertEqual(self.received[0]["payload"]["type"],"health")
        self.assertEqual(bridge.sequence,0)

    def test_input_peer_serialization_preserves_signed_hash_and_64bit_id(self):
        bridge=self.bridge();bridge.entities={"channel:9007199254740993":{"access_hash":-123}}
        raw=bridge.input_peer("channel:9007199254740993")
        self.assertEqual(struct.unpack("<Iqq",raw),(0x27BCBBFC,9007199254740993,-123))
        with self.assertRaises(ProtocolError):bridge.input_peer("channel:99")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/"private/session.json"
        self.arguments=dict(account_id="9007199254740993",display_name="Synthetic Account",api_id=123,
            endpoint={"host":"8.8.8.8","port":5222,"dc_id":2},
            agreement=Agreement(b"k"*256,b"s"*8,"synthetic",1700000000))
    def tearDown(self):self.temp.cleanup()
    def test_private_session_round_trip_without_implicit_overwrite(self):
        save_session(self.path,**self.arguments)
        saved=load_session(self.path)
        self.assertEqual(saved.account_id,self.arguments["account_id"])
        self.assertEqual(saved.agreement.auth_key,b"k"*256)
        if os.name!="nt":
            self.assertEqual(self.path.stat().st_mode&0o777,0o600)
            self.assertEqual(self.path.parent.stat().st_mode&0o777,0o700)
        with self.assertRaises(FileExistsError):save_session(self.path,**self.arguments)
    def test_corrupt_key_scope_local_endpoint_and_execution_flag_rejected(self):
        save_session(self.path,**self.arguments);original=json.loads(self.path.read_text())
        for update in ({"auth_key_hex":"bad"},{"account_id":1.5},{"endpoint":{"host":"127.0.0.1","port":5222,"dc_id":2}},{"execution_enabled":True}):
            self.path.write_text(json.dumps({**original,**update}))
            with self.assertRaises(ProtocolError):load_session(self.path)
    def test_unsafe_file_permissions_and_symlink_rejected(self):
        save_session(self.path,**self.arguments)
        if os.name!="nt":
            self.path.chmod(0o644)
            with self.assertRaises(ProtocolError):load_session(self.path)
            self.path.chmod(0o600)
            link=self.path.parent/"link.json";link.symlink_to(self.path)
            with self.assertRaises(ProtocolError):load_session(link)


if __name__=="__main__":unittest.main()
