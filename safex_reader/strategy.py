"""Independent field evidence for AI tools and read-only signal previews."""
from decimal import Decimal
import re
import unicodedata


MAX_TEXT=16000
NUMBER=r"[0-9]{1,20}(?:\.[0-9]{1,12})?"
SAMPLE="ETH 2500.10 市价多\n2490.20补仓\n止盈2540.30\n\n止损2480.40\n建议仓位各 1%    杠杆 200x\n策略3\n@所有人"


def decimal_text(value):
    return format(value,"f")


# Each rule consumes one labelled field or an explicit entry instruction.
# Never search past unmatched text. A negation, condition or second instruction
# must not disappear just because the remaining numbers match a model proposal.
_SYMBOL = r"(?P<symbol>[A-Z][A-Z0-9]{0,19}(?:[/_-]USDT)?)(?![A-Z0-9./_-])"
_PRICE = rf"(?P<entry>{NUMBER})(?![0-9.]|\s*(?:%|倍|x))"
_KIND = r"(?P<entry_kind>市价|现价|挂单|限价)"
_SIDE = r"(?:做|开)?(?P<direction>多|空)(?:单)?"
_ACTION = rf"{_KIND}\s*{_SIDE}"
_LEV = r"(?P<leverage>[0-9]{1,4})(?![0-9.])"
_SEP = re.compile(r"[\s,;!。、]+")
# End-of-message courtesies only. Never discard a free-form suffix, a condition,
# an additional price or words inserted between fields.
_SIGNOFF = re.compile(
    r"(?:(?:(?:请)?严格带(?:好)?止损|注意风险|辛苦大家了?|@所有人)[\s,;!。、]*)+$"
)
_FIELD_RULES = tuple(re.compile(pattern, re.ASCII | re.IGNORECASE) for pattern in (
    r"(?P<mention>@所有人)",
    r"策(?:略)?\s*:?\s*(?P<label>[0-9]{1,6}|[一二三四五六七八九])(?![0-9.])\s*:?",
    rf"(?:建议\s*)?(?:每笔|市价|挂单|限价)?\s*仓位\s*(?:各|每笔)?\s*:?\s*(?P<percent>{NUMBER})\s*%",
    rf"(?P<percent>{NUMBER})\s*%\s*仓位",
    rf"杠杆(?:倍数)?\s*:?\s*{_LEV}\s*(?:x|倍)?",
    rf"{_LEV}\s*(?:x|倍)\s*杠杆",
    rf"止损控制在\s*(?P<risk_note>{NUMBER})\s*%",
    rf"止损(?:价)?\s*(?:放在|设在|设置为|设为|为|:)?\s*(?P<sl>{NUMBER})(?![0-9.]|\s*%)",
    rf"止(?:盈|赢)(?:价)?\s*(?:看|放在|设在|设置为|设为|为|:)?\s*(?P<tp>{NUMBER})(?![0-9.]|\s*%)",
    rf"补仓(?:价)?\s*:?\s*(?P<add>{NUMBER})(?![0-9.])",
    rf"(?P<add>{NUMBER})\s*补仓",
    rf"{_PRICE}\s*(?P<near>附近)?\s*{_ACTION}",
    rf"{_ACTION}\s*(?:在|@|:)?\s*{_PRICE}(?!\s*补仓(?!价|\s*[:0-9]))",
    _ACTION,
    rf"(?:入场|进场|开仓|参考|委托)(?:价格|价)?\s*:?\s*{_PRICE}",
    rf"(?:开仓方式|订单类型|委托类型)\s*:?\s*{_KIND}",
    rf"方向\s*:?\s*{_SIDE}",
    rf"(?:(?:品种|币种|合约|交易对)\s*:?\s*)?{_SYMBOL}",
))
_REQUIRED = {
    "symbol": "合约", "entry_kind": "开仓类型", "direction": "方向", "entry": "入场价",
    "tp": "止盈", "sl": "止损", "percent": "仓位",
}
_FIELD_NAMES = dict(_REQUIRED, leverage="杠杆", add="补仓", label="策略号", risk_note="风险说明", mention="群提醒")


def _incomplete(reason):
    return dict(candidate=True, extraction_complete=False, fields=None, issues=[reason])


def parse_entry_fields(text):
    """Collect unambiguous evidence in any order without using the AI arguments."""
    if not isinstance(text, str) or len(text) > MAX_TEXT:
        return _incomplete("消息长度或类型无效")
    text = " ".join(unicodedata.normalize("NFKC", text).split())
    text = re.sub(r"市 价", "市价", text)
    text = re.sub(r"^sndk闪迪\s*", "SNDK ", text, flags=re.IGNORECASE | re.ASCII)
    text = re.sub(r"^([A-Za-z]{2,20})(?=[0-9]+(?:\.[0-9]+)?\s*(?:附近\s*)?(?:市价|现价|挂单|限价))", r"\1 ", text)
    values = {}
    pos = 0
    while pos < len(text):
        sep = _SEP.match(text, pos)
        if sep:
            pos = sep.end()
            continue
        if values and _SIGNOFF.fullmatch(text, pos):
            break
        for rule in _FIELD_RULES:
            match = rule.match(text, pos)
            if not match:
                continue
            for key, value in match.groupdict().items():
                if value is None:
                    continue
                if key in values:
                    return _incomplete(f"{_FIELD_NAMES.get(key, '开仓指令')}重复，需核对")
                values[key] = value
            pos = match.end()
            break
        else:
            return _incomplete("原文含无法核实的文字、条件或额外数字，需核对")

    missing = [name for key, name in _REQUIRED.items() if key not in values]
    if missing:
        return _incomplete("缺少明确的" + "、".join(missing))
    if "near" in values and values["entry_kind"] not in ("市价", "现价"):
        return _incomplete("限价委托需要精确入场价")
    label = values.get("label")
    if label and not label.isascii():
        label = str("一二三四五六七八九".index(label) + 1)
    values["label"] = label
    values.setdefault("add", None)
    if values["entry_kind"] == "现价":
        values["entry_kind"] = "市价"
    return _checked_entry(values)


def _checked_entry(values):
    """Check semantics independently of the tool selected by the model."""
    entry=Decimal(values["entry"]);tp=Decimal(values["tp"]);sl=Decimal(values["sl"])
    add=Decimal(values["add"]) if values["add"] else None
    percent=Decimal(values["percent"])
    leverage=int(values["leverage"]) if "leverage" in values else None
    issues=[]
    if any(p<=0 for p in (entry,tp,sl,*(() if add is None else (add,)))):issues.append("价格必须大于零")
    if not 0<percent<=100:issues.append("原文仓位比例必须大于 0 且不超过 100%")
    if leverage is not None and not 1<=leverage<=1000:issues.append("原文杠杆超出解析范围")
    long=values["direction"]=="多"
    if long and not sl<entry<tp:issues.append("做多的止损、参考入场和止盈价格顺序不成立")
    if not long and not tp<entry<sl:issues.append("做空的止盈、参考入场和止损价格顺序不成立")
    if add is not None and not (sl<add<entry if long else entry<add<sl):
        issues.append("补仓价格必须位于参考入场与止损之间；其他补仓方式尚未适配")
    written=values["symbol"].upper()
    base=re.sub(r"[/_-]?USDT$","",written)
    if not base:issues.append("交易品种无效")
    fields={"symbol_as_written":written,"contract_candidate":base+"USDT","settle":"usdt",
            "direction":"LONG" if long else "SHORT","entry_type":"MARKET" if values["entry_kind"]=="市价" else "LIMIT",
            "reference_entry":decimal_text(entry),"add_entry":decimal_text(add) if add is not None else None,
            "take_profit":decimal_text(tp),"stop_loss":decimal_text(sl),
            "position_percent_each_as_written":decimal_text(percent),"position_percent_basis":None,
            "leverage_as_written":leverage,"strategy_label":values["label"]}
    return {"candidate":True,"extraction_complete":not issues,"fields":fields,"issues":issues}
