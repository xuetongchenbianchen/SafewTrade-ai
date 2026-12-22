#!/usr/bin/python3 -I
"""运行即授权已启动的 SafeW 服务开启 AI 自动实盘跟单，无需交互。"""

import argparse
import http.client
import runpy
import sys
from pathlib import Path


def start(api):
    status = api("/status")
    source, engine, ai = status["source"], status["engine"], status["ai"]
    if engine["armed"]:
        print(f"A 群实盘已经开启，新信号跟单 {engine.get('follow_multiplier',1)}×，未重复启动。")
        if "add_mode" in engine and not engine["add_mode"] and "loss_usdt" not in (engine.get("rules") or {}):
            print("当前为旧授权，只开首仓。重新开启 A 群后，新信号可提前挂补仓计划。")
        return
    if engine.get("resume_pending"):
        sys.exit("实盘正在等待自动恢复，未覆盖原授权。可运行 safew-ai 查看进度。")
    peer=source["peer"]
    busy=(any(r["peer"]==peer and not r.get("review") and r.get("state")!="持仓中"
              for r in engine["runs"]) if "runs" in engine else engine["current"])
    if engine["problem"] or engine.get("group_problems",{}).get(peer) or busy:
        sys.exit("账户或 A 群有待核对项，或 A 群有未决委托。请在控制台查看。")
    if not source["connected"] or not source["account"] or (
            source.get("groups") and not source["groups"][0]["connected"]):
        sys.exit("SafeW 尚未连接，请先恢复群消息采集。")
    if not all(ai.get(k) for k in ("enabled", "configured", "running", "automatic")):
        sys.exit("AI 自动跟单尚未就绪，请运行 safew-ai 查看状态。")
    if not engine["configured"]:
        sys.exit("请先在控制台配置 EasiCoin 账户。")
    rules = engine["signal_rules"]
    if not rules:
        sys.exit("服务器未配置交易规则，未开启实盘。")

    args = dict(mode="ai_auto", account=source["account"], peer=source["peer"],
                symbols=",".join(rules["symbols"]), leverage=rules["leverage"])
    cap = args["max_strategies"] = rules.get("max_strategies", "unlimited")
    print("仅授权 A 群，新信号跟单 1×，策略并发", "不限" if cap=="unlimited" else cap, "。B 群授权保持不变。")
    occupied=sum(r["peer"]==peer and not r.get("review") for r in engine.get("runs",[]))
    if occupied:
        print("A 群已有",occupied,"条管理中的策略。停管记录不占并发名额。")
    if "loss_usdt" in rules:
        args.update(sizing="fixed_loss", loss_usdt=rules["loss_usdt"])
        sizing = f"单笔止损预算 {rules['loss_usdt']} USDT，仅开首仓，不含手续费和滑点"
    elif rules["percent"] is None:
        args["sizing"] = "signal"
        sizing = "使用信号原文比例，不另设每笔比例上限"
    else:
        args["percent"] = rules["percent"]
        sizing = f"每笔保证金上限 {rules['percent']}%"

    print(f"SafeW 账号 {source['account']} · {source['group']}（{source['peer']}）")
    print(f"合约 {args['symbols']} · 杠杆上限 {args['leverage']} 倍 · {sizing}")
    if engine.get("entry_defaults"):
        lev = engine["entry_defaults"]["leverage"]
        print(f"多策略按实时仓单核对合约敞口，默认分仓＋全仓 {lev} 倍，明确写了其他倍数的信号将跳过。")
        print("程序不修改交易所设置，已有仓位可能叠加。成交后发现设置不符只暂停该笔管理，不会自动平仓。")
    if "loss_usdt" not in rules:
        print("信号写明补仓价时，首仓全成且保护核实后将提前挂计划限价单。服务离线时仍可能触发成交。")
    print("群内任何成员的匹配消息都可能触发真实交易。校验通过后自动执行，不再逐笔询问。")
    if "auto_resume" in engine:
        print("重启后核验授权，再逐笔核对原有持仓。未能确认的策略暂停管理。手动停止跟单或暂停采集可取消授权。")
    print(api("/account", {})["result"])
    # Running this script authorizes the request. Keep the local API contract unchanged.
    args.update(confirm="确认实盘跟单", trust_group=True)
    try:
        result = api("/arm", args)
        if not api("/status")["engine"]["armed"]:
            sys.exit("复查发现实盘仍处于关闭状态，请运行 safew-ai 核对。")
    except (OSError, http.client.HTTPException, ValueError, KeyboardInterrupt):
        sys.exit("无法确认授权结果，请先运行 safew-ai 查看状态，不要重复提交。")
    print(result["result"])
    print("实盘已开启。退出终端不会停止跟单。")


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    helper = Path(__file__).resolve().parents[1] / "deploy" / "safew-ai"
    try:
        start(runpy.run_path(str(helper))["api"])
    except PermissionError:
        sys.exit("无法读取本机管理凭据，请使用有权限的服务器账号运行。")
    except (OSError, http.client.HTTPException, ValueError, KeyError) as exc:
        sys.exit(f"本地服务检查失败（{type(exc).__name__}），请检查 systemctl status safew-easi。")


if __name__ == "__main__":
    main()
