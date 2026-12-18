import hashlib
import json
from pathlib import Path
import struct
import tempfile
import time
import unittest

from cryptography.hazmat.primitives.asymmetric import rsa
from safex_reader.handshake import (Agreement, DH_PRIME, DH_GEN_OK, SERVER_DH_OK,
    SERVER_DH_INNER, CLIENT_DH_INNER, REQ_DH, SET_CLIENT_DH, aes_ige, factor_pq,
    integer_bytes, is_prime64, negotiate, public_keys, validate_dh, xor)
from safex_reader.protocol import ProtocolError, Reader, REQ_PQ_MULTI_X, RES_PQ_X, blob


def packet(body):
    message_id=((time.time_ns()*(1<<32)//1_000_000_000)&~3)|1
    return struct.pack("<QQI",0,message_id,len(body))+body


class SyntheticServer:
    """Independent RSA_PAD decoder and server side of the three-step exchange."""
    header=b"synthetic transport header"
    def __init__(self, private, *, fault=None):
        self.private=private;self.fault=fault;self.latest=None
        numbers=private.private_numbers();self.n=numbers.public_numbers.n;self.d=numbers.d
        n=integer_bytes(self.n);e=integer_bytes(numbers.public_numbers.e)
        self.fp=hashlib.sha1(blob(n)+blob(e)).digest()[-8:]
        self.pins={f"{int.from_bytes(self.fp,'little'):016x}":(self.n,65537)}
        self.nonce=None;self.server_nonce=b"s"*16;self.secret=2**255+12345
    def encode(self,data):return data
    def read(self,connection,**kwargs):return self.latest
    def pair(self,r):
        r.blob();assert r.take(16)==self.nonce;r.blob();assert r.take(16)==self.server_nonce;r.blob()
    def wrapped(self,constructor,tail):
        return struct.pack("<I",constructor)+blob(b"a"*8)+self.nonce+blob(b"b"*8)+self.server_nonce+blob(b"c"*8)+tail
    def sendall(self,data):
        if data==self.header:return
        r=Reader(data);assert r.ulong()==0;r.ulong();body=Reader(r.take(r.uint()));r.end()
        constructor=body.uint()
        if constructor==REQ_PQ_MULTI_X:
            assert body.uint()==0;assert body.blob()==b"1.0.0"
            body.blob();self.nonce=body.take(16);body.blob();body.end()
            pq=struct.pack("<I",RES_PQ_X)+blob(b"a"*8)+self.nonce+blob(b"b"*8)+self.server_nonce+blob(b"c"*8)
            fingerprint=b"x"*8 if self.fault=="fingerprint" else self.fp
            self.latest=packet(pq+blob(integer_bytes(17*19))+struct.pack("<II",0x1CB5C415,1)+fingerprint)
        elif constructor==REQ_DH:
            assert body.uint()==0;assert body.blob()==b"1.0.0"
            body.blob();assert body.take(16)==self.nonce;body.blob();assert body.take(16)==self.server_nonce
            assert body.blob()==b"\x11";assert body.blob()==b"\x13";assert body.take(8)==self.fp;body.blob()
            encrypted=body.blob();body.end()
            raw=pow(int.from_bytes(encrypted,"big"),self.d,self.n).to_bytes(256,"big")
            temporary=xor(raw[:32],hashlib.sha256(raw[32:]).digest())
            clear=aes_ige(raw[32:],temporary,b"\0"*32,encrypt=False)
            padded=clear[:192][::-1]
            assert hashlib.sha256(temporary+padded).digest()==clear[192:]
            inner=Reader(padded);assert inner.uint()==0xA9F55F95
            assert inner.blob()==integer_bytes(17*19);assert inner.blob()==b"\x11";assert inner.blob()==b"\x13"
            assert inner.take(16)==self.nonce;assert inner.take(16)==self.server_nonce
            self.new_nonce=inner.take(32);assert inner.uint()==1
            a=hashlib.sha1(self.new_nonce+self.server_nonce).digest();b=hashlib.sha1(self.server_nonce+self.new_nonce).digest()
            self.key=a+b[:12];self.iv=b[12:]+hashlib.sha1(self.new_nonce*2).digest()+self.new_nonce[:4]
            prime=DH_PRIME-2 if self.fault=="prime" else DH_PRIME
            ga=pow(3,self.secret,prime)
            if self.fault=="ga":ga=2
            tail=struct.pack("<I",3)+blob(integer_bytes(prime))+blob(integer_bytes(ga))+struct.pack("<I",int(time.time()))
            answer=self.wrapped(SERVER_DH_INNER,tail)
            if self.fault=="nonce":answer=answer[:20]+bytes([answer[20]^1])+answer[21:]
            digest=hashlib.sha1(answer).digest()
            if self.fault=="digest":digest=b"x"*20
            clear=digest+answer;clear+=b"z"*(-len(clear)%16)
            self.latest=packet(self.wrapped(SERVER_DH_OK,blob(aes_ige(clear,self.key,self.iv,encrypt=True))))
        elif constructor==SET_CLIENT_DH:
            assert body.uint()==0;assert body.blob()==b"1.0.0";self.pair(body)
            encrypted=body.blob();body.end()
            clear=aes_ige(encrypted,self.key,self.iv,encrypt=False);digest=clear[:20];inner=Reader(clear[20:])
            assert inner.uint()==CLIENT_DH_INNER;self.pair(inner);assert inner.ulong()==0
            gb=int.from_bytes(inner.blob(),"big")
            assert hashlib.sha1(clear[20:20+inner.offset]).digest()==digest
            self.auth_key=pow(gb,self.secret,DH_PRIME).to_bytes(256,"big")
            nonce_hash=hashlib.sha1(self.new_nonce+b"\x01"+hashlib.sha1(self.auth_key).digest()[:8]).digest()[-16:]
            if self.fault=="confirmation":nonce_hash=b"x"*16
            self.latest=packet(self.wrapped(DH_GEN_OK,nonce_hash))
        else:raise AssertionError("Unexpected or non-handshake request")


class HandshakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.private=rsa.generate_private_key(public_exponent=65537,key_size=2048)

    def test_three_step_exchange_matches_independent_server(self):
        server=SyntheticServer(self.private)
        result=negotiate(server,server,dc_id=1,pins=server.pins)
        self.assertEqual(result.auth_key,server.auth_key)
        self.assertEqual(result.server_salt,xor(server.new_nonce[:8],server.server_nonce[:8]))
        report=result.report()
        self.assertTrue(report["server_identity_verified"])
        self.assertTrue(report["auth_key_established"])
        self.assertFalse(report["account_logged_in"])
        self.assertFalse(report["auth_key_saved"])
        self.assertNotIn(result.auth_key.hex(),json.dumps(report))
        self.assertNotIn(result.auth_key.hex(),repr(result))

    def test_bad_server_pin_nonce_digest_prime_ga_and_confirmation_fail_closed(self):
        for fault in ("fingerprint","nonce","digest","prime","ga","confirmation"):
            with self.subTest(fault=fault):
                server=SyntheticServer(self.private,fault=fault)
                with self.assertRaises(ProtocolError):negotiate(server,server,dc_id=1,pins=server.pins)

    def test_ige_round_trip_block_chaining_and_invalid_lengths(self):
        data=bytes(range(64));key=b"k"*32;iv=b"i"*32
        encrypted=aes_ige(data,key,iv,encrypt=True)
        self.assertEqual(aes_ige(encrypted,key,iv,encrypt=False),data)
        for data,key,iv in ((b"",key,iv),(b"x",key,iv),(b"x"*16,b"k"*16,iv),(b"x"*16,key,b"i"*16)):
            with self.assertRaises(ProtocolError):aes_ige(data,key,iv,encrypt=True)

    def test_dh_prime_is_exact_official_2048_bit_value(self):
        self.assertEqual(DH_PRIME.bit_length(),2048)
        self.assertEqual(hashlib.sha256(DH_PRIME.to_bytes(256,"big")).hexdigest(),
                         "02f85e7687fc6f33ba678226a963b3c8a191b47c890cf30debe17c1d623b5af1")
        validate_dh(3,DH_PRIME,pow(3,2**255+12345,DH_PRIME))
        for g,p,ga in ((1,DH_PRIME,2**2000),(3,DH_PRIME-2,2**2000),(3,DH_PRIME,1),(3,DH_PRIME,DH_PRIME-1)):
            with self.assertRaises(ProtocolError):validate_dh(g,p,ga)

    def test_factor_validates_distinct_prime_factors(self):
        p,q=factor_pq(integer_bytes(1000000007*1000000009))
        self.assertEqual((int.from_bytes(p,"big"),int.from_bytes(q,"big")),(1000000007,1000000009))
        for n in (1,3,17,17*17,2**63,2*3*5*7):
            with self.assertRaises(ProtocolError):factor_pq(integer_bytes(n))

    def test_deterministic_64_bit_primality_rejects_pseudoprimes(self):
        for n in (2,3,1000000007,1000000009):self.assertTrue(is_prime64(n))
        for n in (0,1,4,561,3215031751,341550071728321,2**64):self.assertFalse(is_prime64(n))

    def test_pinned_public_key_matches_fingerprint_and_rejects_tampering(self):
        source=Path(__file__).resolve().parents[1]/"profiles/safex-1.14.0-public-keys.json"
        self.assertIn("7003adde39a790f3",public_keys(source))
        document=json.loads(source.read_text());document["keys"][0]["fingerprint"]="0"*16
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"keys.json";path.write_text(json.dumps(document))
            with self.assertRaises(ProtocolError):public_keys(path)


if __name__=="__main__":unittest.main()
