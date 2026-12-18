import gzip
import hashlib
import json
import secrets
import struct
import time
import unittest
from unittest.mock import Mock, patch

from safex_reader.encrypted import (CipherSession, HELP_GET_CONFIG, MSG_CONTAINER,
    NEW_SESSION, RPC_RESULT, RPC_ERROR, BAD_SALT, REQUEST_WINDOW, ReadOnlyRPC, LoginRPC, RPCFailure,
    derive_key, unpack_gzip, initialized_config_request)
from safex_reader.handshake import Agreement,aes_ige
from safex_reader.protocol import MAX_BYTES,ProtocolError,Reader,blob
from safex_reader.schema import Schema


class EncryptedTests(unittest.TestCase):
    def setUp(self):
        self.agreement=Agreement(bytes(range(256)),b"s"*8,"test",int(time.time()))
        self.session=CipherSession(self.agreement)

    def incoming(self,body,*,message_id=None,salt=None,session=None,padding=12):
        mid=message_id or (((time.time_ns()*(1<<32)//1_000_000_000)&~3)|1)
        clear=(salt or self.session._salt)+(session or self.session._session)+struct.pack("<QII",mid,1,len(body))+body
        padding+=(-(len(clear)+padding)%16)
        clear+=b"p"*padding
        msg_key=hashlib.sha256(self.agreement.auth_key[96:128]+clear).digest()[8:24]
        key,iv=derive_key(self.agreement.auth_key,msg_key,incoming=True)
        return self.session._key_id+msg_key+aes_ige(clear,key,iv,encrypt=True)

    def test_outgoing_sequence_and_noncontent_ack(self):
        counters=[];ids=[]
        for content in (True,False,True):
            mid,packet=self.session.encode(struct.pack("<I",HELP_GET_CONFIG),content=content)
            key,iv=derive_key(self.agreement.auth_key,packet[8:24],incoming=False)
            clear=aes_ige(packet[24:],key,iv,encrypt=False)
            self.assertEqual(clear[:16],self.session._salt+self.session._session)
            self.assertEqual(hashlib.sha256(self.agreement.auth_key[88:120]+clear).digest()[8:24],packet[8:24])
            counters.append(struct.unpack_from("<I",clear,24)[0]);ids.append(mid)
        self.assertEqual(counters,[1,2,3])
        self.assertEqual(ids,sorted(set(ids)))

    def test_valid_response_then_replay_rejected(self):
        body=struct.pack("<I",HELP_GET_CONFIG)
        packet=self.incoming(body)
        self.assertEqual(self.session.decode(packet)[2],body)
        with self.assertRaisesRegex(ProtocolError,"重放"):self.session.decode(packet)

    def test_ciphertext_key_id_and_session_tampering_rejected(self):
        body=struct.pack("<I",HELP_GET_CONFIG)
        valid=self.incoming(body)
        cases=[]
        for position in (0,8,30):
            mutated=bytearray(valid);mutated[position]^=1;cases.append(bytes(mutated))
        cases.extend([self.incoming(body,session=b"w"*8),self.incoming(body,salt=b"w"*8)])
        for packet in cases:
            with self.assertRaises(ProtocolError):self.session.decode(packet)

    def test_time_padding_and_packet_bounds_rejected(self):
        body=struct.pack("<I",HELP_GET_CONFIG)
        future=((int(time.time())+1000)<<32)|1
        for packet in (b"x",self.incoming(body,message_id=future),self.incoming(body*4,padding=0),self.incoming(body,padding=1025)):
            with self.assertRaises(ProtocolError):self.session.decode(packet)

    def test_bounded_gzip_accepts_valid_and_rejects_bomb(self):
        value=struct.pack("<I",HELP_GET_CONFIG)
        self.assertEqual(unpack_gzip(struct.pack("<I",0x3072CFA1)+blob(gzip.compress(value))),value)
        for zipped in (gzip.compress(b"x"*(MAX_BYTES+1)),gzip.compress(value)+b"trailing",b"invalid"):
            with self.assertRaises(ProtocolError):unpack_gzip(struct.pack("<I",0x3072CFA1)+blob(zipped))

    def test_client_identifies_itself_and_request_is_read_only(self):
        r=Reader(initialized_config_request(1234))
        self.assertEqual((r.uint(),r.uint(),r.uint(),r.uint(),r.uint()),(0xDA9B0D0D,177,0xC1CD5EA9,0,1234))
        self.assertEqual(r.blob(),b"SafeX reader prototype")
        for _ in range(5):r.blob()
        self.assertEqual(r.uint(),HELP_GET_CONFIG);r.end()

    def test_dialog_pagination_places_date_before_message_id(self):
        rpc=object.__new__(ReadOnlyRPC)
        captured=[]
        rpc._call=lambda query:captured.append(query)
        rpc.dialogs(1,struct.pack("<I",0x7F3B18EA),offset_id=123,offset_date=1700000000,exclude_pinned=True)
        r=Reader(captured[0])
        self.assertEqual([r.uint() for _ in range(6)],[0xA0F4CB4F,3,1,1700000000,123,0x7F3B18EA])
        self.assertEqual((r.uint(),r.ulong()),(100,0));r.end()

    def test_reader_cannot_submit_login_or_write_rpc(self):
        rpc=object.__new__(ReadOnlyRPC)
        for constructor in (0xB7E085FE,0x95AC5CE4,0x3E72BA19,0xFE05DC9A):
            with self.assertRaisesRegex(ProtocolError,"禁止"):
                rpc._call(struct.pack("<I",constructor))
        self.assertEqual(LoginRPC.ALLOWED-ReadOnlyRPC.ALLOWED,{0xB7E085FE,0x95AC5CE4,0x3E72BA19})

    def test_server_wait_and_revoked_session_are_distinguished(self):
        wait=RPCFailure(420,"FLOOD_WAIT_120")
        self.assertEqual(wait.retry_after,120)
        self.assertFalse(wait.terminal)
        self.assertTrue(RPCFailure(401,"SESSION_REVOKED").terminal)
        self.assertEqual(RPCFailure(429,"RATE_LIMITED").retry_after,60)
        self.assertNotIn("private response",str(RPCFailure(400,"private response")))

    def test_idle_rpc_diagnostics_explain_rejection_without_disclosing_values(self):
        statuses = []
        rpc = ReadOnlyRPC(Mock(), Mock(), self.agreement, on_diagnostic=statuses.append)
        rpc.cipher.decode = Mock()
        ref = 9007199254740992
        rpc._sent = {ref + 4*i for i in range(REQUEST_WINDOW)}
        rpc._completed[ref] = hashlib.sha256(b"done").digest()
        unknown = ref + REQUEST_WINDOW * 4
        cases = [
            (struct.pack("<IQ", RPC_RESULT, unknown) + b"private!", "普通结果", "当前连接无此请求记录"),
            (struct.pack("<IQII", RPC_RESULT, ref+4, RPC_ERROR, 401) + blob(b"private!"),
             "错误结果", "请求已发出但无可比结果"),
            (struct.pack("<IQII8s", BAD_SALT, ref, 1, 48, b"private!"), "salt 更正", "请求已完成"),
            (struct.pack("<IQ", RPC_RESULT, ref-4) + b"private!", "普通结果", "引用早于保留窗口"),
        ]
        with patch("safex_reader.encrypted.select.select", return_value=([1], [], [])):
            for body, label, relation in cases:
                rpc.cipher.decode.return_value = (25, 0, body)
                with self.subTest(label=label), self.assertRaises(ProtocolError) as error:
                    rpc.poll()
                reason = str(error.exception)
                self.assertIn(label, reason)
                self.assertIn(relation, reason)
                self.assertNotRegex(reason, r"private|[0-9]")
        self.assertEqual(statuses, ["rpc_unknown_reference"] * len(cases))
        self.assertEqual(rpc._completed, {ref: hashlib.sha256(b"done").digest()})
        self.assertEqual(rpc.cipher._salt, self.agreement.server_salt)
        rpc.connection.sendall.assert_not_called()


class SchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.schema=Schema()

    def test_safex_old_message_layout_preserves_text_and_64bit_sender(self):
        sender=9007199254740993
        peer=9007199254740995
        body=(struct.pack("<III",0xA66C7EFC,1<<8,17)+struct.pack("<Iq",0x59511722,sender)+
              struct.pack("<Iq",0xA2A5371E,peer)+struct.pack("<I",1700000000)+blob("BTC 做多\n策略原文".encode()))
        result=self.schema.decode(body)
        self.assertEqual(result["message"],"BTC 做多\n策略原文")
        self.assertEqual(result["from_id"]["user_id"],sender)
        self.assertEqual(result["peer_id"]["channel_id"],peer)
        self.assertEqual(result["id"],17)

    def test_user_extra_boolean_does_not_shift_id(self):
        user_id=9007199254740993
        value=self.schema.decode(struct.pack("<IIIq",0x215C4438,0,1<<30,user_id))
        self.assertTrue(value["need_passwd"])
        self.assertEqual(value["id"],user_id)

    def test_safex_layer170_user_in_real_login_response_layout(self):
        user_id=9007199254740993
        flags=(1<<10)|1|2|4|8|16|32|64
        flags2=(1<<30)|(1<<29)|(1<<28)|(1<<10)|(1<<5)|(1<<8)|(1<<9)
        user=(struct.pack("<IIIqq",0xB4C55EAD,flags,flags2,user_id,-123)+
              blob("本机测试".encode())+blob(b"User")+blob(b"fixture")+blob(b"000000")+
              struct.pack("<IIIi",0x4F11BAE1,0x008C703F,1700000000,7)+
              struct.pack("<II",0xB54B5ACF,0)+struct.pack("<II",0xB54B5ACF,0)+
              blob(b"original")+blob(b"fixture@example.invalid"))
        # auth.loginTokenSuccess -> auth.authorization -> custom User.
        body=struct.pack("<III",0x390D5C5E,0x2EA2C0D4,0)+user
        value=self.schema.decode(body,expected="auth.LoginToken")["authorization"]["user"]
        self.assertEqual(value["_"],"user")
        self.assertTrue(value["self"])
        self.assertEqual(value["id"],user_id)
        self.assertEqual(value["stories_max_id"],7)
        self.assertTrue(value["need_passwd"])
        self.assertEqual(value["origin_name"],"original")
        self.assertEqual(value["email"],"fixture@example.invalid")
        with self.assertRaises(ProtocolError):self.schema.decode(body[:-4])
        with self.assertRaises(ProtocolError):self.schema.decode(body+b"tail")

    def test_safex_contact_service_action_has_no_payload(self):
        value=self.schema.decode(struct.pack("<I",0x83D8BDEB),expected="MessageAction")
        self.assertEqual(value,{"_":"messageActionUserIsContact"})
        with self.assertRaises(ProtocolError):
            self.schema.decode(struct.pack("<II",0x83D8BDEB,123),expected="MessageAction")

    def test_safex_channel_extra_boolean_preserves_group_fields(self):
        body=(struct.pack("<IIIqq",0x0AADFC8F,(1<<8)|(1<<13),1<<30,9007199254740993,-123)+
              blob("测试群".encode())+struct.pack("<Ii",0x37C1011C,1700000000))
        value=self.schema.decode(body,expected="Chat")
        self.assertEqual(value["title"],"测试群")
        self.assertEqual(value["id"],9007199254740993)
        self.assertTrue(value["megagroup"])
        self.assertTrue(value["protectedChat"])

    def test_unknown_constructor_flags_type_and_tail_rejected(self):
        for body in (struct.pack("<I",0x12345678),struct.pack("<IIIq",0x215C4438,0,1<<31,3),
                     struct.pack("<Iq",0x59511722,3)+b"tail"):
            with self.assertRaises(ProtocolError):self.schema.decode(body)

    def test_invalid_vector_count_cannot_allocate_unbounded_memory(self):
        # auth.loginTokenSuccess contains auth.authorization, which must be typed.
        with self.assertRaises(ProtocolError):self.schema.decode(struct.pack("<II",0x390D5C5E,0x997275B5))
        # messages.dialogs -> vector<Dialog> with an impossible count.
        with self.assertRaises(ProtocolError):self.schema.decode(struct.pack("<III",0x15BA6C40,0x1CB5C415,0xFFFFFFFF))


if __name__=="__main__":unittest.main()
