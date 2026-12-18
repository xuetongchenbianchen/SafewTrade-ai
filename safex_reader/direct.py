"""Existing Capture interface backed by an independent, normally authorized session."""
import secrets
import socket
import struct
from .encrypted import ReadOnlyRPC
from .protocol import ProtocolError,SafeXTransport
from .schema import Schema
from .session import load_session
from .store import EventError,decimal_id,peer_id


def peer(value):
    if not isinstance(value,dict):return None
    for kind in ("channel","chat","user"):
        if value.get("_")=="peer"+kind.title():return kind+":"+decimal_id(value[kind+"_id"])
    raise ProtocolError("未适配的消息 peer 类型")


def normalize(value,account,*,origin="history",hint="snapshot"):
    if value.get("_") not in ("message","messageService"):return None
    p=peer(value.get("peer_id"))
    if p is None or p.startswith("user:") or value["id"]<=0:return None
    reply=value.get("reply_to") or {}
    media=value.get("media")
    result={"event_kind":"message_upsert","capture_origin":origin,"change_hint":hint,
        "account_id":account,"peer_id":p,"message_id":str(value["id"]),
        "text":value.get("message") or "","sender_id":peer(value.get("from_id")),
        "sent_at":value["date"],"edited_at":value.get("edit_date") or 0,
        "reply_to_id":str(reply["reply_to_msg_id"]) if reply.get("reply_to_msg_id") else None,
        "media_type":media.get("_") if media else None}
    if reply.get("reply_to_peer_id"):
        result["reply_to_peer_id"]=peer(reply["reply_to_peer_id"])
    if any(value.get(k) for k in ("fwd_from","via_bot_id","via_business_bot_id","out","from_scheduled","offline")):
        result["indirect"]=True
    # Ordinary posts can omit from_id (flags.8). Only post (flags.14)
    # attests to channel publication. Neither a display signature nor the
    # dialog's broadcast type identifies an individual author.
    if (value["_"] == "message" and value.get("post") is True
            and p.startswith("channel:") and value.get("from_id") is None):
        result["publisher_id"]=p
    return result


class DirectBridge:
    def __init__(self,*,session_path,profile=None,account_index=0,device_id=None,on_message=None,on_detached=None):
        self.connection=None;self.callback=on_message;self.selected=set();self.sequence=0
        self.stream=secrets.token_hex(16);self.entities={};self.schema=Schema()
        try:
            self.session=load_session(session_path)
            ep=self.session.endpoint
            self.connection=socket.create_connection((ep["host"],ep["port"]),timeout=10)
            transport=SafeXTransport();self.connection.sendall(transport.header)
            self.client=ReadOnlyRPC(self.connection,transport,self.session.agreement,
                                    on_update=self.update,on_diagnostic=self.diagnostic)
            # An authorized key may need several seconds to become available on
            # a fresh connection after QR approval. Keep this wait bounded.
            self.client.config(self.session.api_id,timeout=30)
            users=self.schema.decode(self.client.self_user(),expected="Vector<User>")
            if len(users)!=1 or not users[0].get("self") or decimal_id(users[0]["id"])!=self.session.account_id:
                raise ProtocolError("服务端账号与本地会话不匹配")
            self.meta={"account_id":self.session.account_id,"stream_id":self.stream,
                "backend":"standalone_protocol","source_version":"1.14.0","execution_enabled":False}
            self.rpc=self
        except Exception:
            self.close()
            raise

    def remember(self,result):
        for item in result.get("chats",[]):
            kind="channel" if item["_"].startswith("channel") else "chat"
            self.entities[kind+":"+decimal_id(item["id"])]=item
        for item in result.get("users",[]):
            self.entities["user:"+decimal_id(item["id"])]=item
        if len(self.entities)>20000:raise ProtocolError("群列表实体数量超过上限")

    def input_peer(self,p):
        if p=="user:"+self.session.account_id:return struct.pack("<I",0x7DA07EC9)
        item=self.entities.get(p)
        if item is None:raise ProtocolError("群或分页 peer 尚未取得")
        kind,number=p.split(":")
        number=int(decimal_id(number))
        if kind=="chat":return struct.pack("<Iq",0x35A95CB9,number)
        value=item.get("access_hash")
        if value is None:raise ProtocolError("peer 缺少服务端 access_hash")
        return struct.pack("<Iqq",0x27BCBBFC if kind=="channel" else 0xDDE8A54C,number,value)

    def groups(self):
        groups={}
        for folder in (0,1):
            offset=struct.pack("<I",0x7F3B18EA);offset_id=offset_date=0;seen=set()
            for index in range(100):
                value=self.schema.decode(self.client.dialogs(folder,offset,offset_id,offset_date,index>0))
                if value.get("_") not in ("messages.dialogs","messages.dialogsSlice"):
                    raise ProtocolError("群列表响应类型无效")
                self.remember(value)
                dialogs=value["dialogs"]
                for dialog in dialogs:
                    p=peer(dialog.get("peer"))
                    if p is None or p.startswith("user:"):continue
                    item=self.entities.get(p)
                    if item is None:raise ProtocolError("群列表缺少实体")
                    if item.get("left") or item.get("kicked") or item["_"].endswith("Forbidden"):continue
                    groups[p]={"peer_id":p,"title":item.get("title") or "","megagroup":bool(item.get("megagroup")),
                               "broadcast":item.get("broadcast") is True}
                if len(dialogs)<100:break
                last=dialogs[-1];p=peer(last["peer"]);offset_id=last["top_message"]
                top=next((m for m in value["messages"] if m.get("id")==offset_id and peer(m.get("peer_id"))==p),None)
                offset_date=top.get("date",0) if top else 0
                marker=(p,offset_id,offset_date)
                if not all(marker) or marker in seen:raise ProtocolError("群列表分页无法前进")
                seen.add(marker);offset=self.input_peer(p)
            else:raise ProtocolError("群列表超过分页上限")
        return sorted(groups.values(),key=lambda g:g["peer_id"])

    def watch(self,peers):
        self.selected={peer_id(p) for p in peers}
        if not self.selected:raise ProtocolError("至少选择一个群")
        self.schema.decode(self.client.updates_state())
        return True

    def history(self,p,offset,minimum,limit):
        if p not in self.selected:raise ProtocolError("群未被选中")
        value=self.schema.decode(self.client.history(self.input_peer(p),offset,minimum,limit))
        if value.get("_") not in ("messages.messages","messages.messagesSlice","messages.channelMessages"):
            raise ProtocolError("历史响应类型无效")
        self.remember(value)
        rows=value["messages"]
        events=[normalize(row,self.session.account_id) for row in rows]
        events=[event for event in events if event and event["peer_id"]==p]
        positive=[row["id"] for row in rows if row.get("id",0)>0]
        return {"events":events,"raw_count":len(rows),"oldest_id":min(positive,default=0)}

    def emit(self,event,*,post=None):
        if event["peer_id"] not in self.selected:return
        self.sequence+=1
        if self.callback:
            entity=getattr(self,"entities",{}).get(event["peer_id"],{})
            self.callback({"type":"send","payload":{"type":"event","stream_id":self.stream,"seq":self.sequence,
                "post":post,"broadcast":entity.get("broadcast"),"megagroup":entity.get("megagroup"),
                "event":{**event,"account_id":self.session.account_id,"capture_origin":"live"}}})

    def diagnostic(self,status):
        if self.callback and self.selected:
            self.callback({"type":"send","payload":{"type":"diagnostic","stream_id":self.stream,"status":status}})

    def health(self,status):
        if self.callback and self.selected:self.callback({"type":"send","payload":{"type":"health","stream_id":self.stream,"status":status}})

    def update(self,body):
        if not self.selected:return
        try:
            value=self.schema.decode(body)
            self.process_update(value)
        except (ProtocolError,EventError,KeyError,TypeError):
            self.health("unsupported_or_invalid_protocol_update")

    def process_update(self,value):
        name=value["_"]
        if name in ("updates","updatesCombined"):
            for item in value["updates"]:self.process_update(item)
        elif name=="updateShort":self.process_update(value["update"])
        elif name in ("updateNewMessage","updateNewChannelMessage","updateEditMessage","updateEditChannelMessage"):
            event=normalize(value["message"],self.session.account_id,origin="live",hint="edit" if "Edit" in name else "new")
            if event:self.emit(event,post=value["message"].get("post"))
        elif name=="updateDeleteChannelMessages":
            p="channel:"+decimal_id(value["channel_id"])
            for mid in value["messages"]:self.emit({"event_kind":"message_delete","change_hint":"delete","peer_id":p,"message_id":str(mid)})
        elif name=="updateDeleteMessages":
            self.sequence+=1
            if self.callback:self.callback({"type":"send","payload":{"type":"unscoped_delete","stream_id":self.stream,"seq":self.sequence,
                "account_id":self.session.account_id,"message_ids":[str(m) for m in value["messages"]]}})
        elif name=="updateShortChatMessage":
            p="chat:"+decimal_id(value["chat_id"])
            reply=value.get("reply_to") or {}
            self.emit({"event_kind":"message_upsert","change_hint":"new","peer_id":p,"message_id":str(value["id"]),
                "text":value["message"],"indirect":bool(value.get("fwd_from") or value.get("out") or value.get("via_bot_id")),"sender_id":"user:"+decimal_id(value["from_id"]),"sent_at":value["date"],
                "edited_at":0,"reply_to_peer_id":peer(reply.get("reply_to_peer_id")),"reply_to_id":str(reply["reply_to_msg_id"]) if reply.get("reply_to_msg_id") else None,"media_type":None})
        elif name in ("updatesTooLong","updateChannelTooLong"):
            self.health("server_update_gap")
        elif re_message_update(name):self.health("unsupported_message_update:"+name)

    def ping(self):
        self.client.poll()
        return {"stream_id":self.stream,"seq":self.sequence,"execution_enabled":False}

    def close(self):
        self.selected=set()
        if self.connection:
            self.connection.close();self.connection=None


def re_message_update(name):
    return name.startswith(("updateNew","updateEdit","updateDelete","updateShortChat")) and "Message" in name
