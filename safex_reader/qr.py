"""Loopback-only login, group selection and read-only capture interface."""
from __future__ import annotations

import base64

import io
import json
import os
from pathlib import Path
import re
import socket
import threading
import time

import qrcode
from qrcode.image.svg import SvgPathImage

from .encrypted import LoginRPC
from .handshake import negotiate,public_keys
from .protocol import BOOTSTRAP_URLS,ProtocolError,SafeXTransport,fetch_bootstrap,unique_endpoints
from .schema import Schema
from .session import save_session,valid_endpoint
from .store import decimal_id

ROOT=Path(__file__).resolve().parents[1]

class QRLogin:
    def _login(self):
        self.set("connecting","正在连接 SafeW 服务")
        if os.name!="nt" and self.client_config.stat().st_mode&0o077:
            raise ProtocolError("客户端配置权限过宽，请设为 0600")
        with self.client_config.open("rb") as stream:client=json.loads(stream.read(16385))
        api_id,api_hash=client["api_id"],client["api_hash"]
        if not isinstance(api_id,int) or isinstance(api_id,bool) or not 0<api_id<2**31 or not re.fullmatch(r"[a-fA-F0-9]{32}",api_hash):
            raise ProtocolError("客户端注册配置无效")
        config=None
        for source in BOOTSTRAP_URLS:
            try:config=fetch_bootstrap(source);break
            except (OSError,ProtocolError):continue
        if config is None:raise ProtocolError("公开连接配置暂时不可用")
        pins=public_keys(ROOT/"profiles/safex-1.14.0-public-keys.json")
        schema=Schema();changed=threading.Event();connection=None;rpc=None
        authorized_hint=False;saved=False
        def on_update(body):
            try:
                value=schema.decode(body)
                def find(value):
                    if isinstance(value,dict):
                        if value.get("_")=="updateLoginToken":return True
                        return any(find(v) for k,v in value.items() if k in ("updates","update"))
                    if isinstance(value,list):return any(find(v) for v in value)
                    return False
                if find(value):changed.set()
            except ProtocolError:
                # No group has been selected and capture has not started yet.
                # These startup updates are not presented as captured evidence.
                pass
        def connect(endpoint):
            nonlocal connection,rpc,agreement,current_config,current_endpoint
            if connection:connection.close()
            current_endpoint=valid_endpoint(endpoint)
            connection=socket.create_connection((endpoint["host"],endpoint["port"]),timeout=10)
            transport=SafeXTransport()
            agreement=negotiate(connection,transport,dc_id=endpoint["dc_id"],pins=pins)
            rpc=LoginRPC(connection,transport,agreement,on_update=on_update)
            current_config=schema.decode(rpc.config(api_id))
            current_endpoint={**endpoint,"dc_id":current_config["this_dc"]}
        agreement=current_config=current_endpoint=None
        try:
            failure=None
            for endpoint in unique_endpoints(config):
                try:connect(endpoint);failure=None;break
                except (OSError,ProtocolError) as error:failure=error
            if failure:raise failure
            value=schema.decode(rpc.export_token(api_id,api_hash),expected="auth.LoginToken")
            deadline=time.monotonic()+600;migrations=set()
            while not self.stop.is_set() and time.monotonic()<deadline:
                kind=value.get("_")
                if kind=="auth.loginToken":
                    token=value["token"]
                    if not isinstance(token,bytes) or not 1<=len(token)<=4096:raise ProtocolError("登录二维码令牌格式无效")
                    uri="safew://login?token="+base64.urlsafe_b64encode(token).decode().rstrip("=")
                    output=io.BytesIO();qrcode.make(uri,image_factory=SvgPathImage).save(output)
                    self.set("scan","请在手机 SafeW 内扫码，并核对新设备后确认登录",qr=output.getvalue(),
                        expires=value["expires"],qr_version=self.qr_version+1)
                    while not self.stop.is_set() and time.time()<value["expires"] and not changed.is_set():rpc.poll(timeout=1)
                    if self.stop.is_set():return
                    changed.clear()
                    raw=rpc.export_token(api_id,api_hash)
                    authorized_hint=raw[:4]==b"\x5e\x5c\x0d\x39"
                    value=schema.decode(raw,expected="auth.LoginToken")
                elif kind=="auth.loginTokenMigrateTo":
                    dc=value["dc_id"]
                    if dc in migrations or len(migrations)>=3:raise ProtocolError("登录节点迁移未能完成")
                    migrations.add(dc)
                    options=[o for o in current_config["dc_options"] if o["id"]==dc and not o.get("ipv6") and not o.get("media_only") and not o.get("secret")]
                    if not options:raise ProtocolError("缺少登录目标节点配置")
                    target=options[0]
                    self.set("connecting","正在完成账号连接",qr=None)
                    connect({"host":target["ip_address"],"port":target["port"],"dc_id":dc})
                    changed.clear()
                    raw=rpc.import_token(value["token"],api_id)
                    authorized_hint=raw[:4]==b"\x5e\x5c\x0d\x39"
                    value=schema.decode(raw,expected="auth.LoginToken")
                elif kind=="auth.loginTokenSuccess":
                    authorized_hint=True
                    auth=value["authorization"]
                    if auth.get("_")!="auth.authorization":raise ProtocolError("登录授权类型尚未适配")
                    user=auth["user"]
                    if not user.get("self"):raise ProtocolError("登录响应缺少本人账号标记")
                    account=decimal_id(user["id"])
                    name=" ".join(filter(None,[user.get("first_name"),user.get("last_name")]))
                    save_session(self.session_file,account_id=account,display_name=name,api_id=api_id,
                        endpoint=current_endpoint,agreement=agreement)
                    saved=True
                    self.set("authorized","登录已确认；新会话已保存在本机",account={"account_id":account,"display_name":name},qr=None)
                    return
                else:raise ProtocolError("尚未适配的登录响应类型")
            if not self.stop.is_set():raise ProtocolError("扫码等待已结束，可点击重试")
        finally:
            if authorized_hint and not saved and rpc:
                try:rpc.log_out()
                except Exception:pass
            if connection:connection.close()
