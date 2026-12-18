"""SafeX 1.14.0 server-authenticated, account-free key agreement.

The CLI discards the negotiated key. Never log or JSON-encode Agreement itself.
This module cannot log in an account, read chats, or submit trading orders.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import math
from pathlib import Path
import secrets
import socket
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from .protocol import (ProtocolError, Reader, SafeXTransport, blob, plain_envelope,
                       req_pq, parse_res_pq)

# Known safe 2048-bit MTProto DH prime from the protocol specification:
# https://core.telegram.org/mtproto/auth_key
DH_PRIME = int(
    "c71caeb9c6b1c9048e6c522f70f13f73980d40238e3e21c14934d037563d930f"
    "48198a0aa7c14058229493d22530f4dbfa336f6e0ac925139543aed44cce7c37"
    "20fd51f69458705ac68cd4fe6b6b13abdc9746512969328454f18faf8c595f64"
    "2477fe96bb2a941d5bcd1d4ac8cc49880708fa9b378e3c4f3a9060bee67cf9a4"
    "a4a695811051907e162753b56b0f6b410dba74d8a84b2a14b3144e0ef1284754"
    "fd17ed950d5965b4b9dd46582db1178d169c6bc465b0d6ff9ca3928fef5b9ae4"
    "e418fc15e83ebea0f87fa9ff5eed70050ded2849f47bf959d956850ce929851f"
    "0d8115f635b105ee2e4e15d04b2454bf6f4fadf034b10403119cd8e3b92fcc5b"
,16)
REQ_DH = 0x70CDB6D1
SERVER_DH_OK = 0x1E8AA02A
SERVER_DH_INNER = 0x6B6B3F08
CLIENT_DH_INNER = 0x0B25F6BA
SET_CLIENT_DH = 0xC701216D
DH_GEN_OK = 0xA8018AC9


def xor(a,b):
    if len(a)!=len(b):raise ProtocolError("异或数据长度无效")
    return bytes(x^y for x,y in zip(a,b))


def aes_ige(data,key,iv,*,encrypt):
    if not data or len(data)%16 or len(key)!=32 or len(iv)!=32:
        raise ProtocolError("AES-IGE 参数长度无效")
    cipher=Cipher(algorithms.AES(key),modes.ECB())
    transform=cipher.encryptor() if encrypt else cipher.decryptor()
    previous_cipher,previous_plain=iv[:16],iv[16:]
    output=[]
    for i in range(0,len(data),16):
        block=data[i:i+16]
        if encrypt:
            value=xor(transform.update(xor(block,previous_cipher)),previous_plain)
            previous_plain,previous_cipher=block,value
        else:
            value=xor(transform.update(xor(block,previous_plain)),previous_cipher)
            previous_cipher,previous_plain=block,value
        output.append(value)
    transform.finalize()
    return b"".join(output)


def integer_bytes(value):
    return value.to_bytes((value.bit_length()+7)//8,"big")


def public_keys(path):
    document=json.loads(Path(path).read_text(encoding="utf-8"))
    result={}
    for item in document["keys"]:
        n,e=int(item["modulus_hex"],16),item["exponent"]
        fingerprint=int.from_bytes(hashlib.sha1(blob(integer_bytes(n))+blob(integer_bytes(e))).digest()[-8:],"little")
        if n.bit_length()!=2048 or e!=65537 or item["fingerprint"]!=f"{fingerprint:016x}":
            raise ProtocolError("固定 RSA 公钥参数或指纹无效")
        result[item["fingerprint"]]=(n,e)
    if not result:raise ProtocolError("未提供核对过的服务端 RSA 公钥")
    return result


def rsa_pad(data,key):
    if len(data)>144:raise ProtocolError("RSA_PAD 明文超过协议上限")
    n,e=key
    for _ in range(128):
        padded=data+secrets.token_bytes(192-len(data))
        temporary=secrets.token_bytes(32)
        encrypted=aes_ige(padded[::-1]+hashlib.sha256(temporary+padded).digest(),temporary,b"\0"*32,encrypt=True)
        value=int.from_bytes(xor(temporary,hashlib.sha256(encrypted).digest())+encrypted,"big")
        if value<n:return pow(value,e,n).to_bytes(256,"big")
    raise ProtocolError("RSA_PAD 随机填充未能满足模数约束")


def is_prime64(n):
    if not 2<=n<2**64:return False
    for p in (2,3,5,7,11,13,17,19,23,29,31,37):
        if n%p==0:return n==p
    d=n-1;s=0
    while d%2==0:d//=2;s+=1
    for base in (2,325,9375,28178,450775,9780504,1795265022):
        if base%n==0:continue
        value=pow(base,d,n)
        if value in (1,n-1):continue
        for _ in range(s-1):
            value=value*value%n
            if value==n-1:break
        else:return False
    return True


def factor_pq(pq,*,timeout=3):
    n=int.from_bytes(pq,"big")
    if not 3<n<2**63 or is_prime64(n):raise ProtocolError("服务端 pq 不是有效半素数")
    until=time.monotonic()+timeout
    factor=2 if n%2==0 else 1
    while factor in (1,n):
        if time.monotonic()>until:raise ProtocolError("pq 分解超时")
        x=secrets.randbelow(n-3)+2;y=x;c=secrets.randbelow(n-1)+1;factor=1
        for i in range(200000):
            x=(x*x+c)%n;y=(y*y+c)%n;y=(y*y+c)%n
            factor=math.gcd(abs(x-y),n)
            if factor!=1:break
            if i%512==0 and time.monotonic()>until:raise ProtocolError("pq 分解超时")
    p,q=sorted((factor,n//factor))
    if p==q or p*q!=n or not all(x<2**32 and is_prime64(x) for x in (p,q)):
        raise ProtocolError("pq 分解结果无效")
    return integer_bytes(p),integer_bytes(q)


def body_reader(envelope):
    r=Reader(envelope)
    if r.ulong()!=0 or r.ulong()%4 not in (1,3):raise ProtocolError("未授权握手消息头无效")
    result=Reader(r.take(r.uint()));r.end()
    return result


def random_segment():return blob(secrets.token_hex(8).encode("ascii"))


def nonce_pair(r,nonce,server_nonce):
    r.blob(64)
    if not hmac.compare_digest(r.take(16),nonce):raise ProtocolError("服务端 DH 客户端 nonce 不匹配")
    r.blob(64)
    if not hmac.compare_digest(r.take(16),server_nonce):raise ProtocolError("服务端 DH nonce 不匹配")
    r.blob(64)


def validate_dh(g,prime,ga):
    # Unknown primes are rejected instead of accepting an unverified group.
    if prime!=DH_PRIME:raise ProtocolError("服务端 DH 素数不在已核对范围内")
    conditions={2:prime%8==7,3:prime%3==2,4:True,5:prime%5 in (1,4),
                6:prime%24 in (19,23),7:prime%7 in (3,5,6)}
    if not conditions.get(g,False):raise ProtocolError("服务端 DH 生成元无效")
    if not 2**1984<ga<prime-2**1984:raise ProtocolError("服务端 DH 公共值超出安全范围")


@dataclass(repr=False)
class Agreement:
    auth_key: bytes=field(repr=False)
    server_salt: bytes=field(repr=False)
    rsa_fingerprint: str
    server_time: int

    def report(self):
        return {"server_identity_verified":True,"auth_key_established":True,
                "rsa_fingerprint":self.rsa_fingerprint,"server_time":self.server_time,
                "auth_key_saved":False,"account_logged_in":False,
                "group_messages_verified":False,"execution_enabled":False}


def negotiate(connection,transport,*,dc_id,pins,timeout=10):
    nonce=secrets.token_bytes(16)
    def exchange(body):
        connection.sendall(transport.encode(plain_envelope(body)))
        return transport.read(connection,timeout=timeout)
    connection.sendall(transport.header)
    envelope=exchange(req_pq(nonce))
    summary=parse_res_pq(envelope,nonce)
    fingerprint=next((fp for fp in summary["rsa_fingerprints"] if fp in pins),None)
    if fingerprint is None:raise ProtocolError("服务端 RSA 公钥不匹配固定的安装包公钥")
    r=body_reader(envelope);r.uint();r.blob(64);r.take(16);r.blob(64)
    server_nonce=r.take(16);r.blob(64);pq=r.blob(8)
    p,q=factor_pq(pq)
    new_nonce=secrets.token_bytes(32)
    inner=(struct.pack("<I",0xA9F55F95)+blob(pq)+blob(p)+blob(q)+nonce+server_nonce+
           new_nonce+struct.pack("<i",dc_id))
    encrypted=rsa_pad(inner,pins[fingerprint])
    request=(struct.pack("<II",REQ_DH,0)+blob(b"1.0.0")+random_segment()+nonce+
             random_segment()+server_nonce+blob(p)+blob(q)+struct.pack("<Q",int(fingerprint,16))+
             random_segment()+blob(encrypted))
    r=body_reader(exchange(request))
    if r.uint()!=SERVER_DH_OK:raise ProtocolError("服务端拒绝 DH 参数请求或返回未知类型")
    nonce_pair(r,nonce,server_nonce)
    encrypted_answer=r.blob(4096);r.end()
    a=hashlib.sha1(new_nonce+server_nonce).digest()
    b=hashlib.sha1(server_nonce+new_nonce).digest()
    key=a+b[:12]
    iv=b[12:]+hashlib.sha1(new_nonce+new_nonce).digest()+new_nonce[:4]
    clear=aes_ige(encrypted_answer,key,iv,encrypt=False)
    digest,serialized=clear[:20],clear[20:]
    answer=Reader(serialized)
    if answer.uint()!=SERVER_DH_INNER:raise ProtocolError("服务端加密 DH 类型无效")
    nonce_pair(answer,nonce,server_nonce)
    g=answer.uint();prime=int.from_bytes(answer.blob(256),"big");ga=int.from_bytes(answer.blob(256),"big")
    server_time=answer.uint()
    if not 0<=len(serialized)-answer.offset<=15 or not hmac.compare_digest(digest,hashlib.sha1(serialized[:answer.offset]).digest()):
        raise ProtocolError("服务端 DH 响应摘要或填充无效")
    if abs(server_time-time.time())>300:raise ProtocolError("服务端时间偏差过大，停止密钥协商")
    validate_dh(g,prime,ga)
    for _ in range(16):
        private=int.from_bytes(secrets.token_bytes(256),"big")
        gb=pow(g,private,prime)
        if 2**1984<gb<prime-2**1984:break
    else:raise ProtocolError("无法生成有效的客户端 DH 公共值")
    auth_key=pow(ga,private,prime).to_bytes(256,"big")
    client_inner=(struct.pack("<I",CLIENT_DH_INNER)+random_segment()+nonce+random_segment()+
                  server_nonce+random_segment()+struct.pack("<Q",0)+blob(integer_bytes(gb)))
    clear=hashlib.sha1(client_inner).digest()+client_inner
    clear+=secrets.token_bytes(-len(clear)%16)
    encrypted=aes_ige(clear,key,iv,encrypt=True)
    request=(struct.pack("<II",SET_CLIENT_DH,0)+blob(b"1.0.0")+random_segment()+nonce+
             random_segment()+server_nonce+random_segment()+blob(encrypted))
    r=body_reader(exchange(request))
    if r.uint()!=DH_GEN_OK:raise ProtocolError("服务端未确认密钥协商成功；本原型不自动重试")
    nonce_pair(r,nonce,server_nonce)
    received_hash=r.take(16);r.end()
    expected=hashlib.sha1(new_nonce+b"\x01"+hashlib.sha1(auth_key).digest()[:8]).digest()[-16:]
    if not hmac.compare_digest(received_hash,expected):raise ProtocolError("服务端密钥确认摘要无效")
    return Agreement(auth_key,xor(new_nonce[:8],server_nonce[:8]),fingerprint,server_time)


def key_check(endpoint,*,pins,timeout=10):
    """Negotiate one anonymous key, report only booleans/public metadata, discard it."""
    started=time.monotonic()
    try:
        with socket.create_connection((endpoint["host"],endpoint["port"]),timeout=timeout) as connection:
            connection.settimeout(timeout)
            result=negotiate(connection,SafeXTransport(),dc_id=endpoint["dc_id"],pins=pins,timeout=timeout)
        report=result.report()
        del result
        return {**endpoint,**report,"elapsed_seconds":round(time.monotonic()-started,3)}
    except (OSError,ProtocolError) as error:
        return {**endpoint,"server_identity_verified":False,"auth_key_established":False,
                "error_type":type(error).__name__,"error":str(error),
                "elapsed_seconds":round(time.monotonic()-started,3),"account_logged_in":False,
                "group_messages_verified":False,"execution_enabled":False}
