"""Private storage only for a new session explicitly confirmed by the user."""
from dataclasses import dataclass,field
import json
import os
from pathlib import Path
import ipaddress
import time

from .handshake import Agreement
from .protocol import ProtocolError
from .store import decimal_id


def valid_endpoint(value):
    try:
        host=ipaddress.IPv4Address(value["host"])
        port=value["port"];dc_id=value["dc_id"]
    except (KeyError,ValueError,TypeError) as error:raise ProtocolError("会话节点格式无效") from error
    if not host.is_global or isinstance(port,bool) or not isinstance(port,int) or not 1<=port<=65535 or isinstance(dc_id,bool) or not isinstance(dc_id,int) or not 1<=dc_id<=100:
        raise ProtocolError("会话节点地址、端口或数据中心编号无效")
    return {"host":str(host),"port":port,"dc_id":dc_id}


@dataclass(repr=False)
class SavedSession:
    account_id: str
    api_id: int
    endpoint: dict
    agreement: Agreement=field(repr=False)
    display_name: str=""


def save_session(path,*,account_id,display_name,api_id,endpoint,agreement):
    target=Path(path).expanduser()
    account_id=decimal_id(account_id)
    endpoint=valid_endpoint(endpoint)
    if isinstance(api_id,bool) or not isinstance(api_id,int) or not 0<api_id<2**31 or len(agreement.auth_key)!=256 or len(agreement.server_salt)!=8:
        raise ProtocolError("登录会话参数无效")
    target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    # Never overwrite an existing account/session implicitly.
    fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    document={"version":1,"account_id":account_id,"display_name":display_name,
        "api_id":api_id,"endpoint":endpoint,"auth_key_hex":agreement.auth_key.hex(),
        "server_salt_hex":agreement.server_salt.hex(),"rsa_fingerprint":agreement.rsa_fingerprint,
        "server_time":agreement.server_time,"approved_at":int(time.time()),"execution_enabled":False}
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(document,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def load_session(path):
    target=Path(path).expanduser()
    if target.is_symlink():raise ProtocolError("会话文件不能为符号链接")
    if os.name!="nt" and target.stat().st_mode&0o077:raise ProtocolError("会话文件权限过宽，需要设为 0600")
    try:
        with target.open("rb") as stream:document=json.loads(stream.read(16385))
        if document["version"]!=1 or document["execution_enabled"] is not False:raise ValueError()
        account=decimal_id(document["account_id"])
        endpoint=valid_endpoint(document["endpoint"])
        api_id=document["api_id"]
        key=bytes.fromhex(document["auth_key_hex"]);salt=bytes.fromhex(document["server_salt_hex"])
        if len(key)!=256 or len(salt)!=8 or isinstance(api_id,bool) or not isinstance(api_id,int) or not 0<api_id<2**31:
            raise ValueError()
        agreement=Agreement(key,salt,document["rsa_fingerprint"],document["server_time"])
        return SavedSession(account,api_id,endpoint,agreement,document.get("display_name",""))
    except (KeyError,TypeError,ValueError) as error:raise ProtocolError("本地登录会话格式无效") from error
