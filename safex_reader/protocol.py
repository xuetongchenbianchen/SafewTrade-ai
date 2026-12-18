"""Bounded, unauthenticated SafeX 1.14.0 bootstrap and req_pq probe.

No phone access, account login, auth-key generation, or message RPCs. A nonce
echo is protocol evidence only; server identity is not verified at this stage.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import secrets
import socket
import struct
import time
import urllib.request

BOOTSTRAP_URLS = (
    "https://gitlab.com/chat1293649/secret/-/raw/main/gate.go",
    "https://bitbucket.org/chat888/safew/raw/main/config.yaml",
)
CONFIG_SIMPLE = 0x5A592A6C
ACCESS_POINT = 0x4679B65F
IP_PORT = 0xD433AD73
REQ_PQ_X = 0x1448F48E
REQ_PQ_MULTI_X = 0x8876C23A
RES_PQ_X = 0x0684AE8A
MAX_BYTES = 4 * 1024 * 1024
MAX_BOOTSTRAP_BYTES = 64 * 1024


class ProtocolError(ValueError):
    pass


class Reader:
    def __init__(self, data):
        if not isinstance(data, bytes) or len(data) > MAX_BYTES:
            raise ProtocolError("协议数据类型或长度无效")
        self.data = data
        self.offset = 0

    def take(self, count):
        if count < 0 or self.offset + count > len(self.data):
            raise ProtocolError("协议数据被截断")
        value = self.data[self.offset:self.offset+count]
        self.offset += count
        return value

    def uint(self):
        return struct.unpack("<I", self.take(4))[0]

    def ulong(self):
        return struct.unpack("<Q", self.take(8))[0]

    def blob(self, maximum=4096):
        size = self.take(1)[0]
        header = 1
        if size == 254:
            size = int.from_bytes(self.take(3), "little")
            header = 4
            if size < 254:
                raise ProtocolError("非规范的 TL 字节串长度")
        elif size == 255:
            raise ProtocolError("无效的 TL 字节串长度")
        if size > maximum:
            raise ProtocolError("TL 字节串超过上限")
        result = self.take(size)
        if any(self.take(-(header+size) % 4)):
            raise ProtocolError("TL 字节串填充无效")
        return result

    def end(self):
        if self.offset != len(self.data):
            raise ProtocolError("协议数据存在未解释的尾部")


def blob(value):
    if not isinstance(value, bytes) or len(value) > 0xFFFFFF:
        raise ProtocolError("TL 字节串长度无效")
    header = bytes([len(value)]) if len(value) < 254 else b"\xfe"+len(value).to_bytes(3,"little")
    return header+value+b"\0"*(-(len(header)+len(value)) % 4)


def parse_bootstrap(raw, *, now=None):
    if not isinstance(raw, bytes) or len(raw) > MAX_BOOTSTRAP_BYTES:
        raise ProtocolError("连接配置过大或格式无效")
    try:
        document = json.loads(raw)
        encoded = document["fields"]["data"]["stringValue"]
        binary = base64.b64decode(encoded, validate=True)
    except (ValueError, KeyError, TypeError) as error:
        raise ProtocolError("连接配置 JSON 或 Base64 格式无效") from error
    r = Reader(binary)
    if r.uint() != CONFIG_SIMPLE:
        raise ProtocolError("未知的 SafeX 连接配置类型")
    date, expires, count = r.uint(), r.uint(), r.uint()
    current = time.time() if now is None else now
    if date > current+300 or expires <= current or expires <= date:
        raise ProtocolError("连接配置过期或时间范围无效")
    if not 1 <= count <= 16:
        raise ProtocolError("连接配置规则数量无效")
    endpoints = []
    for _ in range(count):
        if r.uint() != ACCESS_POINT:
            raise ProtocolError("未知的连接规则类型")
        phone_rule = r.blob(256)
        dc_id, total = r.uint(), r.uint()
        if phone_rule:
            raise ProtocolError("此原型不解释按手机号匹配的连接规则")
        if not 1 <= dc_id <= 100 or not 1 <= total <= 16:
            raise ProtocolError("连接节点数量或数据中心编号无效")
        for _ in range(total):
            if r.uint() != IP_PORT:
                raise ProtocolError("尚未支持此连接节点类型")
            address = ipaddress.IPv4Address(r.uint())
            port = r.uint()
            if not address.is_global or not 1 <= port <= 65535:
                raise ProtocolError("连接配置含无效地址或端口")
            endpoints.append({"dc_id":dc_id,"host":str(address),"port":port})
    r.end()
    return {"date":date,"expires":expires,"endpoints":endpoints,
            "sha256":hashlib.sha256(raw).hexdigest(),"config_signature_verified":False}


def fetch_bootstrap(url=BOOTSTRAP_URLS[0], *, timeout=10):
    if url not in BOOTSTRAP_URLS:
        raise ProtocolError("仅允许安装包中已核对的公开配置 URL")
    request = urllib.request.Request(url,headers={"User-Agent":"SafeX-readonly-protocol-research/0.2"})
    # Default TLS verification stays enabled. Redirect targets are checked as well.
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.url != url:
            raise ProtocolError("公开配置发生重定向，请先核对新地址")
        raw = response.read(MAX_BOOTSTRAP_BYTES+1)
    return {**parse_bootstrap(raw),"source_url":url}


def unique_endpoints(config):
    seen = set()
    result = []
    for endpoint in config["endpoints"]:
        key = (endpoint["host"],endpoint["port"])
        if key not in seen:
            seen.add(key)
            result.append(endpoint)
    return result


def req_pq(nonce, *, prefix=b"", suffix=b""):
    if not isinstance(nonce,bytes) or len(nonce) != 16:
        raise ProtocolError("握手 nonce 必须为 16 字节")
    if not prefix:
        prefix = secrets.token_hex(8).encode("ascii")
    if not suffix:
        suffix = secrets.token_hex(8).encode("ascii")
    if not 8 <= len(prefix) <= 32 or not 8 <= len(suffix) <= 32:
        raise ProtocolError("握手随机段长度无效")
    # beginHandshake's resolved vtable selects req_pq_multi_x, not req_pq_x.
    # flags=0 and version="1.0.0" are initialized by the original client.
    return struct.pack("<II",REQ_PQ_MULTI_X,0)+blob(b"1.0.0")+blob(prefix)+nonce+blob(suffix)


def plain_envelope(body, *, now_ns=None):
    if not body or len(body) % 4 or len(body) > MAX_BYTES-20:
        raise ProtocolError("握手消息体长度无效")
    stamp = time.time_ns() if now_ns is None else now_ns
    message_id = (stamp*(1<<32)//1_000_000_000) & ~3
    if not 0 < message_id < 2**64:
        raise ProtocolError("握手消息时间无效")
    return struct.pack("<QQI",0,message_id,len(body))+body


def parse_res_pq(envelope, nonce):
    r = Reader(envelope)
    if r.ulong() != 0:
        raise ProtocolError("初始握手不应包含账号授权密钥编号")
    message_id = r.ulong()
    if message_id % 4 not in (1,3):
        raise ProtocolError("服务端消息编号无效")
    length = r.uint()
    body = Reader(r.take(length))
    r.end()
    if body.uint() != RES_PQ_X:
        raise ProtocolError("服务端响应不是 SafeX resPQ_x")
    body.blob(64)
    echoed = body.take(16)
    body.blob(64)
    server_nonce = body.take(16)
    body.blob(64)
    pq = body.blob(8)
    if echoed != nonce:
        raise ProtocolError("握手 nonce 不匹配")
    if not any(server_nonce) or not pq or not 1 < int.from_bytes(pq,"big") < 2**63:
        raise ProtocolError("服务端握手参数无效")
    if body.uint() != 0x1CB5C415:
        raise ProtocolError("服务端 RSA 指纹列表格式无效")
    count = body.uint()
    if not 1 <= count <= 16:
        raise ProtocolError("服务端 RSA 指纹数量无效")
    fingerprints = [f"{body.ulong():016x}" for _ in range(count)]
    body.end()
    return {"response_constructor":f"{RES_PQ_X:08x}","nonce_echo_verified":True,
            "pq_hex":pq.hex(),"rsa_fingerprints":fingerprints,
            "server_identity_verified":False,"account_logged_in":False,
            "group_messages_verified":False,"execution_enabled":False}


class SafeXTransport:
    """1.14.0 default transport: prefixed/XOR-masked obfuscated abridged TCP.

    Reimplemented from Connection::sendData in the installed APK's ARM64 library.
    CTR counters persist across header, length and payload, and across reads.
    This is wire compatibility, not server authentication or account encryption.
    """
    def __init__(self, *, entropy=secrets.token_bytes):
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError as error:
            raise ProtocolError("请先安装 requirements.txt 中的 cryptography 依赖") from error
        raw_length = 16 + (entropy(1)[0] & 15)
        prefix = bytearray(entropy(raw_length+4))
        prefix[3] = raw_length
        prefix[raw_length-9] = 1
        forbidden = (b"\xdd"*4,b"\xee"*4,b"POST",b"GET ",b"HEAD",b"OPTI",b"\x16\x03\x01\x02")
        for _ in range(100):
            header = bytearray(entropy(64))
            if header[0] != 0xEF and header[:4] not in forbidden and any(header[4:8]):
                break
        else:
            raise ProtocolError("不能生成有效的随机传输头")
        header[56:60] = b"\xef"*4
        reverse = header[::-1]
        self.encrypt = Cipher(algorithms.AES(bytes(header[8:40])),modes.CTR(bytes(header[40:56]))).encryptor()
        self.decrypt = Cipher(algorithms.AES(bytes(reverse[8:40])),modes.CTR(bytes(reverse[40:56]))).decryptor()
        encrypted = self.encrypt.update(bytes(header))
        header[56:64] = encrypted[56:64]
        self.header = bytes(prefix)+bytes(b^prefix[i%16] for i,b in enumerate(header))

    def encode(self, packet):
        if not packet or len(packet) % 4 or len(packet) > MAX_BYTES:
            raise ProtocolError("传输数据包长度无效")
        size = len(packet)//4
        framing = bytes([size]) if size < 127 else b"\x7f"+size.to_bytes(3,"little")
        return self.encrypt.update(framing+packet)

    def read(self, connection, *, timeout=8):
        deadline = time.monotonic()+timeout
        def exact(size):
            parts = []
            remaining = size
            while remaining:
                budget = deadline-time.monotonic()
                if budget <= 0:
                    raise TimeoutError("初始握手响应超过总读取时限")
                connection.settimeout(budget)
                block = connection.recv(remaining)
                if not block:
                    raise ProtocolError("服务端在完整握手响应前关闭连接")
                parts.append(self.decrypt.update(block))
                remaining -= len(block)
            return b"".join(parts)
        first = exact(1)[0]
        if first >= 128:
            raise ProtocolError("初始握手收到意外的 quick-ack 标记")
        size = first if first < 127 else int.from_bytes(exact(3),"little")
        if not 1 <= size <= MAX_BYTES//4:
            raise ProtocolError("服务端传输数据包长度无效")
        packet = exact(size*4)
        if len(packet) == 4:
            code = struct.unpack("<i",packet)[0]
            raise ProtocolError("服务端传输错误："+str(code))
        return packet


def probe_endpoint(endpoint, *, timeout=8):
    address = ipaddress.ip_address(endpoint["host"])
    if not isinstance(address, ipaddress.IPv4Address) or not address.is_global:
        raise ProtocolError("仅探测公开配置中的公网 IPv4 节点")
    nonce = secrets.token_bytes(16)
    packet = plain_envelope(req_pq(nonce))
    transport = SafeXTransport()
    started = time.monotonic()
    connected = False
    try:
        with socket.create_connection((str(address),endpoint["port"]),timeout=timeout) as connection:
            connected = True
            connection.settimeout(timeout)
            connection.sendall(transport.header+transport.encode(packet))
            response = parse_res_pq(transport.read(connection,timeout=timeout),nonce)
        return {**endpoint,**response,"tcp_connected":True,"handshake_response_verified":True,
                "elapsed_seconds":round(time.monotonic()-started,3)}
    except (OSError,ProtocolError) as error:
        return {**endpoint,"tcp_connected":connected,"handshake_response_verified":False,
                "error_type":type(error).__name__,"error":str(error),
                "elapsed_seconds":round(time.monotonic()-started,3),
                "server_identity_verified":False,"account_logged_in":False,
                "group_messages_verified":False,"execution_enabled":False}
