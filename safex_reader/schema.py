"""Bounded TL data decoder, with a frozen base schema and explicit SafeX deltas.

Schemas are treated as data; no eval, generated imports, reflection or execution.
Unknown constructors/flags and trailing bytes are errors, never guessed fields.
"""
from dataclasses import dataclass
from pathlib import Path
import math
import re
import struct

from .protocol import ProtocolError, Reader


@dataclass(frozen=True)
class Definition:
    name: str
    fields: tuple
    result: str


class Schema:
    def __init__(self,paths=None):
        root=Path(__file__).resolve().parents[1]/"schemas"
        paths=paths or [root/"telegram-layer176.tl",root/"telegram-layer177.tl",root/"safex-1.14.0-overrides.tl"]
        self.definitions={}
        for path in paths:
            text=re.sub(r"//[^\n]*","",Path(path).read_text(encoding="utf-8"))
            if "---functions---" in text:text=text.split("---functions---",1)[0]
            for line in text.split(";"):
                line=line.strip().replace("---types---","").strip()
                if not line:continue
                match=re.fullmatch(r"([A-Za-z0-9_.]+)#([a-fA-F0-9]+)\s*(.*?)\s*=\s*(.+)",line,re.S)
                if not match:raise ProtocolError("TL 类型定义格式无效")
                name,constructor,fields,result=match.groups()
                if name=="vector":continue
                fields=tuple(tuple(field.split(":",1)) for field in fields.split())
                if any(len(field)!=2 for field in fields):raise ProtocolError("TL 字段定义格式无效")
                self.definitions[int(constructor,16)]=Definition(name,fields,result)

    def decode(self,data,*,expected="Object"):
        reader=Reader(data)
        budget=[10000]
        value=self._read(reader,expected,0,budget)
        reader.end()
        return value

    def _read(self,r,kind,depth,budget):
        if depth>32 or budget[0]<=0:raise ProtocolError("TL 类型嵌套或对象数量超过上限")
        budget[0]-=1
        if kind in ("int","#"):return struct.unpack("<i" if kind=="int" else "<I",r.take(4))[0]
        if kind=="long":return struct.unpack("<q",r.take(8))[0]
        if kind=="double":
            value=struct.unpack("<d",r.take(8))[0]
            if not math.isfinite(value):raise ProtocolError("TL 浮点值无效")
            return value
        if kind in ("int128","int256"):return r.take(16 if kind=="int128" else 32)
        if kind in ("string","bytes"):
            value=r.blob(65532)
            if kind=="bytes":return value
            try:return value.decode("utf-8")
            except UnicodeDecodeError as error:raise ProtocolError("TL 文字不是有效 UTF-8") from error
        vector=re.fullmatch(r"(Vector|vector)<(.+)>",kind)
        if vector:
            if vector[1]=="Vector" and r.uint()!=0x1CB5C415:raise ProtocolError("TL 向量标记无效")
            count=r.uint()
            if count>10000 or count>(len(r.data)-r.offset)//4:raise ProtocolError("TL 向量数量无效")
            return [self._read(r,vector[2],depth+1,budget) for _ in range(count)]
        constructor=r.uint()
        if constructor in (0xBC799737,0x997275B5):
            if kind not in ("Bool","Object"):raise ProtocolError("TL 布尔值出现在错误类型中")
            return constructor==0x997275B5
        definition=self.definitions.get(constructor)
        if definition is None:raise ProtocolError("尚未适配的 SafeX 类型："+f"{constructor:08x}")
        if kind not in ("Object",definition.result):
            # Some TL schemas use a concrete bare constructor name in a vector.
            if kind!=definition.name:raise ProtocolError("TL 返回类型不匹配")
        value={"_":definition.name}
        masks={}
        for name,field_type in definition.fields:
            conditional=re.fullmatch(r"([A-Za-z0-9_]+)\.([0-9]+)\?(.+)",field_type)
            if conditional:
                flag,bit,actual=conditional.groups();bit=int(bit)
                if bit>31 or flag not in value:raise ProtocolError("TL flags 定义顺序无效")
                masks[flag]=masks.get(flag,0)|(1<<bit)
                present=bool(value[flag]&(1<<bit))
                if actual=="true":value[name]=present
                else:value[name]=self._read(r,actual,depth+1,budget) if present else None
            else:
                value[name]=self._read(r,field_type,depth+1,budget)
                if field_type=="#":masks.setdefault(name,0)
        for flag,known in masks.items():
            if value[flag]&~known:raise ProtocolError("尚未适配的 SafeX flags："+definition.name+"."+flag)
        return value
