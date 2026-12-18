"""Single-flight MTProto2 RPC; read APIs and normal login use separate allowlists."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import socket
import struct
import time
import threading
import select
import zlib

from .handshake import aes_ige, negotiate
from . import __version__
from .protocol import MAX_BYTES, ProtocolError, Reader, SafeXTransport, blob

HELP_GET_CONFIG = 0xC4F9186B
RPC_RESULT = 0xF35C6D01
RPC_ERROR = 0x2144CA19
GZIP_PACKED = 0x3072CFA1
MSG_CONTAINER = 0x73F1F8DC
MSGS_ACK = 0x62D6B459
NEW_SESSION = 0x9EC20908
BAD_SALT = 0xEDAB447B
REQUEST_WINDOW = 256


def derive_key(auth_key,msg_key,*,incoming):
    if len(auth_key)!=256 or len(msg_key)!=16:raise ProtocolError("MTProto2 密钥长度无效")
    x=8 if incoming else 0
    a=hashlib.sha256(msg_key+auth_key[x:x+36]).digest()
    b=hashlib.sha256(auth_key[40+x:76+x]+msg_key).digest()
    return a[:8]+b[8:24]+a[24:],b[:8]+a[8:24]+b[24:]


class CipherSession:
    def __init__(self,agreement):
        self._key=agreement.auth_key
        self._key_id=hashlib.sha1(self._key).digest()[-8:]
        self._salt=agreement.server_salt
        self._session=secrets.token_bytes(8)
        self._counter=0
        self._last_outgoing=0
        self._seen=set()

    def encode(self,body,*,content=True):
        if not body or len(body)%4 or len(body)>MAX_BYTES-128:raise ProtocolError("只读 RPC 消息长度无效")
        message_id=max((time.time_ns()*(1<<32)//1_000_000_000)&~3,self._last_outgoing+4)
        self._last_outgoing=message_id
        sequence=self._counter*2+int(content)
        if content:self._counter+=1
        clear=self._salt+self._session+struct.pack("<QII",message_id,sequence,len(body))+body
        clear+=secrets.token_bytes(12+(-(len(clear)+12)%16))
        msg_key=hashlib.sha256(self._key[88:120]+clear).digest()[8:24]
        key,iv=derive_key(self._key,msg_key,incoming=False)
        return message_id,self._key_id+msg_key+aes_ige(clear,key,iv,encrypt=True)

    def decode(self,packet):
        if len(packet)<72 or (len(packet)-24)%16 or len(packet)>MAX_BYTES:
            raise ProtocolError("加密响应长度无效")
        if not hmac.compare_digest(packet[:8],self._key_id):raise ProtocolError("加密响应授权密钥编号不匹配")
        msg_key=packet[8:24]
        key,iv=derive_key(self._key,msg_key,incoming=True)
        clear=aes_ige(packet[24:],key,iv,encrypt=False)
        expected=hashlib.sha256(self._key[96:128]+clear).digest()[8:24]
        if not hmac.compare_digest(expected,msg_key):raise ProtocolError("加密响应消息摘要不匹配")
        if not hmac.compare_digest(clear[8:16],self._session):raise ProtocolError("加密响应会话编号不匹配")
        message_id,seq,length=struct.unpack_from("<QII",clear,16)
        if message_id%4 not in (1,3) or not time.time()-300<message_id/(1<<32)<time.time()+30:
            raise ProtocolError("服务端消息编号或时间无效")
        if message_id in self._seen or (len(self._seen)>=1000 and message_id<min(self._seen)):
            raise ProtocolError("服务端消息重放或过旧")
        if length%4 or not 0<length<=len(clear)-44 or not 12<=len(clear)-32-length<=1024:
            raise ProtocolError("加密响应消息体长度或填充无效")
        # Salt changes may only be applied by authenticated service messages below.
        # For initial traffic, the server may report a new salt in such a message.
        body=clear[32:32+length]
        if not hmac.compare_digest(clear[:8],self._salt) and struct.unpack_from("<I",body)[0] not in (BAD_SALT,NEW_SESSION,MSG_CONTAINER):
            raise ProtocolError("服务端 salt 不匹配")
        self._seen.add(message_id)
        if len(self._seen)>1000:self._seen.remove(min(self._seen))
        return message_id,seq,body


def unpack_gzip(body):
    if len(body)<4 or struct.unpack_from("<I",body)[0]!=GZIP_PACKED:return body
    r=Reader(body);r.uint();packed=r.blob(MAX_BYTES);r.end()
    try:
        decoder=zlib.decompressobj(31)
        output=decoder.decompress(packed,MAX_BYTES+1)
        if len(output)>MAX_BYTES or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ProtocolError("gzip 响应超过上限或包含尾部数据")
        return output
    except zlib.error as error:raise ProtocolError("gzip 响应无效") from error


def initialized_request(api_id,query):
    if isinstance(api_id,bool) or not isinstance(api_id,int) or not 0<api_id<2**31:
        raise ProtocolError("客户端 API ID 无效")
    # Honest prototype identity; no spoofed installer, certificate or device ID.
    init=(struct.pack("<III",0xC1CD5EA9,0,api_id)+blob(b"SafeX reader prototype")+
          blob(b"Python 3")+blob(__version__.encode())+blob(b"zh-hans")+blob(b"")+blob(b"zh-hans")+
          query)
    return struct.pack("<II",0xDA9B0D0D,177)+init


def initialized_config_request(api_id):
    return initialized_request(api_id,struct.pack("<I",HELP_GET_CONFIG))


class RPCFailure(ProtocolError):
    def __init__(self,code,message):
        self.code=code
        self.message=message if re.fullmatch(r"[A-Z0-9_]{1,160}",message) else "SERVER_RPC_ERROR"
        wait=re.fullmatch(r"FLOOD_WAIT_([0-9]+)",self.message)
        self.retry_after=int(wait[1]) if wait else (60 if code==429 else 0)
        self.terminal=code==401
        super().__init__("服务端拒绝请求："+str(code)+" "+self.message)


class ReadOnlyRPC:
    ALLOWED={HELP_GET_CONFIG,0xA0F4CB4F,0x4423E6C5,0xEDD4882A,0x25939651,0x0D91A548}
    def __init__(self,connection,transport,agreement,*,on_update=None,on_diagnostic=None):
        self.connection=connection;self.transport=transport;self.cipher=CipherSession(agreement)
        self.on_update=on_update
        self.on_diagnostic=on_diagnostic
        self._completed={}
        self.initialized=False;self.api_id=None
        self._sent=set();self._first_sent=None
        self._lock=threading.RLock()
    def _send(self,body,*,content=True):
        message_id,packet=self.cipher.encode(body,content=content)
        self.connection.sendall(self.transport.encode(packet))
        if content:
            self._first_sent=self._first_sent or message_id
            self._sent.add(message_id)
            if len(self._sent)>REQUEST_WINDOW:
                oldest=min(self._sent)
                self._sent.remove(oldest)
                self._completed.pop(oldest,None)
        return message_id

    def _process(self,message_id,sequence,body,depth=0):
        if depth>3:raise ProtocolError("响应容器嵌套过深")
        body=unpack_gzip(body);r=Reader(body);constructor=r.uint();actions=[]
        if constructor==MSG_CONTAINER:
            count=r.uint()
            if not 1<=count<=64:raise ProtocolError("响应容器数量无效")
            for _ in range(count):
                mid,seq,size=r.ulong(),r.uint(),r.uint()
                if mid>=message_id or mid%4 not in (1,3) or size%4:raise ProtocolError("响应容器消息头无效")
                actions.extend(self._process(mid,seq,r.take(size),depth+1))
            r.end()
        elif constructor==RPC_RESULT:
            reference=r.ulong();value=unpack_gzip(r.take(len(body)-r.offset))
            if len(value)<4:raise ProtocolError("RPC 结果被截断")
            actions.append(("result",reference,value))
        elif constructor==MSGS_ACK:
            if r.uint()!=0x1CB5C415:raise ProtocolError("ACK 列表格式无效")
            count=r.uint()
            if count>128:raise ProtocolError("ACK 列表超过上限")
            for _ in range(count):r.ulong()
            r.end()
        elif constructor==NEW_SESSION:
            first,unique,salt=r.ulong(),r.ulong(),r.take(8);r.end()
            if first!=self._first_sent and first not in self._sent:raise ProtocolError("新会话确认不属于当前客户端")
            self.cipher._salt=salt
        elif constructor==BAD_SALT:
            bad_id,bad_seq,code,new_salt=r.ulong(),r.uint(),r.uint(),r.take(8);r.end()
            actions.append(("salt",bad_id,(bad_seq,code,new_salt)))
        elif constructor==0xA7EFF811:
            r.ulong();r.uint();code=r.uint();r.end()
            raise ProtocolError("服务端报告消息格式或时间错误："+str(code))
        elif self.on_update is not None:
            self.on_update(body)
        else:raise ProtocolError("未支持的 RPC 服务响应："+f"{constructor:08x}")
        if sequence%2:
            self._send(struct.pack("<IIIQ",MSGS_ACK,0x1CB5C415,1,message_id),content=False)
        return actions

    def _diagnostic(self, status):
        if self.on_diagnostic:
            self.on_diagnostic(status)

    def _idle_error(self, kind, reference, value):
        """Only fixed labels enter capture diagnostics, never IDs, server text or salt."""
        if kind == "salt":
            received = "salt 更正"
        elif value[:4] == struct.pack("<I", RPC_ERROR):
            received = "错误结果"
        else:
            received = "普通结果"
        if reference in self._completed:
            relation = "请求已完成"
        elif reference in self._sent:
            relation = "请求已发出但无可比结果"
        elif len(self._sent) == REQUEST_WINDOW and reference < min(self._sent):
            relation = "引用早于保留窗口"
        else:
            relation = "当前连接无此请求记录"
        return ProtocolError(f"没有等待请求时收到 RPC 结果，停止本次连接 · {received} · {relation}")

    def _select_reply(self, actions, pending=None):
        """Validate the whole container before returning a single response.

        decode() and _process() have already authenticated the envelope and
        acknowledged it. A new envelope may repeat a completed read, but a
        matching request ID alone is insufficient to discard its result.
        """
        selected = None
        for kind, reference, value in actions:
            if pending is not None and reference == pending:
                if selected is None:
                    selected = (kind, value)
                    continue
                if kind == "result" and selected[0] == "result" and hmac.compare_digest(selected[1], value):
                    self._diagnostic("rpc_duplicate_result")
                    continue
                self._diagnostic("rpc_conflicting_result")
                raise ProtocolError("同一请求收到冲突的 RPC 响应")
            digest = self._completed.get(reference)
            if kind == "result" and digest is not None:
                if not hmac.compare_digest(digest, hashlib.sha256(value).digest()):
                    self._diagnostic("rpc_conflicting_result")
                    raise ProtocolError("已完成请求的 RPC 响应内容不一致")
                self._diagnostic("rpc_duplicate_result")
                continue
            self._diagnostic("rpc_unknown_reference")
            if pending is None:
                raise self._idle_error(kind, reference, value)
            raise ProtocolError("RPC 响应不属于当前请求")
        return selected

    def _call(self,query,api_id=None,*,timeout=10):
        if not isinstance(query,bytes) or len(query)<4 or struct.unpack_from("<I",query)[0] not in self.ALLOWED:
            raise ProtocolError("此客户端禁止提交该 RPC")
        with self._lock:
            if api_id is not None:
                if self.api_id is not None and api_id!=self.api_id:raise ProtocolError("会话 API ID 不能改变")
                self.api_id=api_id
            request=query if self.initialized else initialized_request(self.api_id,query)
            pending=self._send(request)
            until=time.monotonic()+timeout;retry=False
            for _ in range(32):
                budget=until-time.monotonic()
                if budget<=0:raise ProtocolError("RPC 等待超时")
                actions=self._process(*self.cipher.decode(self.transport.read(self.connection,timeout=budget)))
                reply=self._select_reply(actions,pending)
                if reply is None:continue
                kind,value=reply
                if kind=="salt":
                    bad_seq,code,new_salt=value
                    if code!=48 or retry:raise ProtocolError("无效或重复的 salt 重试")
                    retry=True;self.cipher._salt=new_salt;pending=self._send(request)
                    continue
                if struct.unpack_from("<I",value)[0]==RPC_ERROR:
                    error=Reader(value);error.uint();code=error.uint();message=error.blob().decode("utf-8","replace");error.end()
                    raise RPCFailure(code,message)
                if struct.unpack_from("<I",query)[0] in ReadOnlyRPC.ALLOWED:
                    self._completed[pending]=hashlib.sha256(value).digest()
                self.initialized=True
                return value
            raise ProtocolError("RPC 服务响应过多，停止等待")

    def config(self,api_id,*,timeout=10):
        return self._call(struct.pack("<I",HELP_GET_CONFIG),api_id,timeout=timeout)

    def self_user(self):
        return self._call(struct.pack("<IIII",0x0D91A548,0x1CB5C415,1,0xF7C1B13F))

    def dialogs(self,folder,offset_peer,offset_id=0,offset_date=0,exclude_pinned=False):
        query=(struct.pack("<IIIii",0xA0F4CB4F,2|int(exclude_pinned),folder,offset_date,offset_id)+
               offset_peer+struct.pack("<iQ",100,0))
        return self._call(query)

    def history(self,peer,offset,minimum,limit):
        if not 0<=offset<2**31 or not 0<=minimum<2**31 or not 1<=limit<=100:
            raise ProtocolError("历史请求参数超出范围")
        return self._call(struct.pack("<I",0x4423E6C5)+peer+struct.pack("<iiiiiiQ",offset,0,0,limit,0,minimum,0))

    def updates_state(self):
        return self._call(struct.pack("<I",0xEDD4882A))

    def poll(self,*,timeout=0):
        with self._lock:
            if select.select([self.connection],[],[],timeout)[0]:
                actions=self._process(*self.cipher.decode(self.transport.read(self.connection)))
                self._select_reply(actions)


class LoginRPC(ReadOnlyRPC):
    """Normal new-client login only. Confirmation must occur in the user's app."""
    ALLOWED=ReadOnlyRPC.ALLOWED|{0xB7E085FE,0x95AC5CE4,0x3E72BA19}
    def export_token(self,api_id,api_hash,*,timeout=10):
        if not isinstance(api_hash,str) or not re.fullmatch(r"[a-fA-F0-9]{32}",api_hash):
            raise ProtocolError("客户端 API hash 格式无效")
        query=struct.pack("<Ii",0xB7E085FE,api_id)+blob(api_hash.encode())+struct.pack("<II",0x1CB5C415,0)
        return self._call(query,api_id,timeout=timeout)
    def import_token(self,token,api_id,*,timeout=10):
        if not isinstance(token,bytes) or not 1<=len(token)<=4096:raise ProtocolError("登录令牌格式无效")
        return self._call(struct.pack("<I",0x95AC5CE4)+blob(token),api_id,timeout=timeout)
    def log_out(self,*,timeout=10):
        return self._call(struct.pack("<I",0x3E72BA19),timeout=timeout)


def config_check(endpoint,*,pins,api_id,timeout=10):
    started=time.monotonic()
    try:
        with socket.create_connection((endpoint["host"],endpoint["port"]),timeout=timeout) as connection:
            transport=SafeXTransport()
            agreement=negotiate(connection,transport,dc_id=endpoint["dc_id"],pins=pins,timeout=timeout)
            result=ReadOnlyRPC(connection,transport,agreement).config(api_id,timeout=timeout)
            from .schema import Schema
            config=Schema().decode(result)
            if not isinstance(config,dict) or config.get("_")!="config":
                raise ProtocolError("公共配置响应类型不匹配")
            report={**agreement.report(),"encrypted_rpc_response_received":True,
                    "rpc_result_constructor":f"{struct.unpack_from('<I',result)[0]:08x}","rpc_result_bytes":len(result),
                    "config_decoded":True,"this_dc":config["this_dc"],"dc_options_count":len(config["dc_options"])}
        del agreement
        return {**endpoint,**report,"elapsed_seconds":round(time.monotonic()-started,3)}
    except (OSError,ProtocolError) as error:
        return {**endpoint,"encrypted_rpc_response_received":False,"error_type":type(error).__name__,
                "error":str(error),"account_logged_in":False,"group_messages_verified":False,
                "execution_enabled":False,"elapsed_seconds":round(time.monotonic()-started,3)}
