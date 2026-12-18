import base64
import io
import ipaddress
import json
import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from safex_reader.protocol import (ACCESS_POINT, CONFIG_SIMPLE, IP_PORT, REQ_PQ_MULTI_X,
    RES_PQ_X, MAX_BYTES, ProtocolError, Reader, SafeXTransport, blob, fetch_bootstrap,
    parse_bootstrap, parse_res_pq, plain_envelope, probe_endpoint, req_pq, unique_endpoints)


def configuration(*, address="8.8.8.8", port=5222, date=1700000000, expires=2100000000, phone=b""):
    endpoint=struct.pack("<III",IP_PORT,int(ipaddress.IPv4Address(address)),port)
    rule=struct.pack("<I",ACCESS_POINT)+blob(phone)+struct.pack("<II",1,1)+endpoint
    binary=struct.pack("<IIII",CONFIG_SIMPLE,date,expires,2)+rule+rule
    return json.dumps({"fields":{"data":{"stringValue":base64.b64encode(binary).decode()}}}).encode()


def response(nonce, *, constructor=RES_PQ_X, message_id=1, pq=b"\x01\x43", server_nonce=b"s"*16):
    body=(struct.pack("<I",constructor)+blob(b"prefix-padding")+nonce+blob(b"middle-padding")+
          server_nonce+blob(b"suffix-padding")+blob(pq)+struct.pack("<IIQ",0x1CB5C415,1,0x1234567890ABCDEF))
    return struct.pack("<QQI",0,message_id,len(body))+body


class ProtocolTests(unittest.TestCase):
    def test_public_config_endianness_and_endpoint_deduplication(self):
        config=parse_bootstrap(configuration(),now=1800000000)
        self.assertEqual(len(config["endpoints"]),2)
        self.assertEqual(unique_endpoints(config),[{"host":"8.8.8.8","port":5222,"dc_id":1}])
        self.assertFalse(config["config_signature_verified"])

    def test_config_rejects_expired_future_and_conditional_rules(self):
        for raw in (configuration(expires=1800000000),configuration(date=1900000000),configuration(phone=b"+86")):
            with self.subTest(raw=raw),self.assertRaises(ProtocolError):
                parse_bootstrap(raw,now=1800000001)

    def test_config_rejects_local_addresses_and_invalid_ports(self):
        for address,port in (("127.0.0.1",5222),("10.0.0.1",5222),("169.254.169.254",80),("8.8.8.8",0),("8.8.8.8",65536)):
            with self.subTest(address=address,port=port),self.assertRaises(ProtocolError):
                parse_bootstrap(configuration(address=address,port=port),now=1800000000)

    def test_config_rejects_unknown_types_and_unbounded_counts(self):
        raw=json.loads(configuration())
        binary=bytearray(base64.b64decode(raw["fields"]["data"]["stringValue"]))
        for offset,value in ((0,0),(12,1000000),(16,0),(28,1000000)):
            malformed=bytearray(binary);struct.pack_into("<I",malformed,offset,value)
            raw["fields"]["data"]["stringValue"]=base64.b64encode(malformed).decode()
            with self.assertRaises(ProtocolError):
                parse_bootstrap(json.dumps(raw).encode(),now=1800000000)

    def test_config_oversize_bad_json_and_bad_base64(self):
        for raw in (b"x"*(MAX_BYTES+1),b"{",b"[]",b'{"fields":{"data":{"stringValue":"@@"}}}'):
            with self.assertRaises(ProtocolError):parse_bootstrap(raw)

    def test_no_arbitrary_bootstrap_url_or_tls_override(self):
        with patch("urllib.request.urlopen") as request:
            with self.assertRaises(ProtocolError):fetch_bootstrap("http://127.0.0.1/")
            request.assert_not_called()

    def test_tl_strings_lengths_padding_and_truncation(self):
        for length in (0,1,3,4,253,254,255,4096):
            value=b"x"*length;r=Reader(blob(value))
            self.assertEqual(r.blob(),value);r.end()
        for malformed in (b"\xff",b"\xfe\x01\x00\x00x\0\0\0",b"\x01x\x01\0",b"\x02x"):
            with self.assertRaises(ProtocolError):Reader(malformed).blob()

    def test_req_pq_has_native_custom_schema(self):
        nonce=bytes(range(16))
        r=Reader(req_pq(nonce,prefix=b"a"*8,suffix=b"z"*32))
        self.assertEqual(r.uint(),REQ_PQ_MULTI_X)
        self.assertEqual(r.uint(),0)
        self.assertEqual(r.blob(),b"1.0.0")
        self.assertEqual(r.blob(),b"a"*8)
        self.assertEqual(r.take(16),nonce)
        self.assertEqual(r.blob(),b"z"*32);r.end()

    def test_plain_envelope_has_no_account_auth_key(self):
        body=req_pq(b"n"*16)
        r=Reader(plain_envelope(body,now_ns=1800000000123456789))
        self.assertEqual(r.ulong(),0)
        self.assertEqual(r.ulong()%4,0)
        self.assertEqual(r.take(r.uint()),body);r.end()

    def test_res_pq_checks_nonce_and_never_claims_authenticated(self):
        result=parse_res_pq(response(b"n"*16),b"n"*16)
        self.assertTrue(result["nonce_echo_verified"])
        self.assertFalse(result["server_identity_verified"])
        self.assertFalse(result["account_logged_in"])
        self.assertFalse(result["execution_enabled"])
        self.assertEqual(result["rsa_fingerprints"],["1234567890abcdef"])

    def test_res_pq_rejects_wrong_nonce_schema_empty_params_and_tail(self):
        cases=[response(b"x"*16),response(b"n"*16,constructor=0x05162463),
               response(b"n"*16,message_id=4),response(b"n"*16,pq=b""),
               response(b"n"*16,server_nonce=b"\0"*16),response(b"n"*16)+b"\0"*4]
        for raw in cases:
            with self.assertRaises(ProtocolError):parse_res_pq(raw,b"n"*16)

    def test_abridged_bounds_and_entropy_rejection(self):
        transport=SafeXTransport()
        for raw in (b"",b"x",b"x"*(MAX_BYTES+4)):
            with self.assertRaises(ProtocolError):transport.encode(raw)
        with self.assertRaises(ProtocolError):SafeXTransport(entropy=lambda n:b"\0"*n)

    def test_local_socket_end_to_end_fragmented_server_response(self):
        client,server=socket.socketpair()
        errors=[]
        def peer():
            try:
                server.settimeout(5)
                def take(size):
                    output=b""
                    while len(output)<size:
                        part=server.recv(size-len(output))
                        if not part:raise AssertionError("client closed")
                        output+=part
                    return output
                # Independently decode the client header and verify the request.
                start=take(4);prefix=start+take(start[3])
                assert prefix[prefix[3]-9]==1
                header=bytes(v^prefix[i%16] for i,v in enumerate(take(64)))
                decrypt=Cipher(algorithms.AES(header[8:40]),modes.CTR(header[40:56])).decryptor()
                decoded=decrypt.update(header)
                assert decoded[56:60]==b"\xef"*4
                reverse=header[::-1]
                encrypt=Cipher(algorithms.AES(reverse[8:40]),modes.CTR(reverse[40:56])).encryptor()
                length=decrypt.update(take(1))[0]
                packet=Reader(decrypt.update(take(length*4)))
                assert packet.ulong()==0;assert packet.ulong()%4==0
                body=Reader(packet.take(packet.uint()));packet.end()
                assert body.uint()==REQ_PQ_MULTI_X
                assert body.uint()==0
                assert body.blob()==b"1.0.0"
                body.blob();nonce=body.take(16);body.blob();body.end()
                answer=response(nonce)
                wire=encrypt.update(bytes([len(answer)//4])+answer)
                for byte in wire:server.sendall(bytes([byte]))
            except Exception as error:errors.append(error)
            finally:server.close()
        thread=threading.Thread(target=peer);thread.start()
        with patch("socket.create_connection",return_value=client):
            result=probe_endpoint({"host":"8.8.8.8","port":5222,"dc_id":1})
        thread.join(timeout=6)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors,errors)
        self.assertTrue(result["handshake_response_verified"],result)
        self.assertFalse(result["group_messages_verified"])

    def test_closed_connection_cannot_be_reported_as_handshake_success(self):
        client,server=socket.socketpair();server.close()
        with patch("socket.create_connection",return_value=client):
            result=probe_endpoint({"host":"8.8.8.8","port":5222,"dc_id":1})
        self.assertFalse(result["handshake_response_verified"])
        self.assertTrue(result["tcp_connected"])

    def test_no_connection_to_local_addresses(self):
        with patch("socket.create_connection") as connect:
            with self.assertRaises(ProtocolError):probe_endpoint({"host":"127.0.0.1","port":5222})
            connect.assert_not_called()


if __name__=="__main__":unittest.main()
