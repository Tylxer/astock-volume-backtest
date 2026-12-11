# -*- coding: utf-8 -*-
"""腾讯云 SCF 云函数：A股连续放量策略每日回测 / 环境可行性验证。

设计约束：
  - 纯 Python 标准库，零第三方依赖（云函数默认环境即可运行）
  - 不依赖 curl 命令（云函数环境通常没有）
  - 代码目录只读，结果写入 /tmp
  - 入口 main_handler(event, context) 兼容腾讯云 SCF
  - 自包含：自动拉股票列表 + 日K，不依赖任何本地缓存文件

通过 event 控制模式：
  event = {}                       -> 验证模式（40只小样本，快速）
  event = {"mode": "full"}         -> 全市场回测
  event = {"mode": "verify"}       -> 同默认验证模式

返回 dict 含 overall 与各项检查结果，SCF 控制台日志可直接查看。
"""
import json
import os
import sys
import tempfile
import time
import urllib.request
import urllib.error
from datetime import datetime

_TMP = tempfile.gettempdir()
RESULT_PATH = os.path.join(_TMP, "backtest_result.json")
REPORT_PATH = os.path.join(_TMP, "backtest_report.md")

SINA_LIST = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
             "Market_Center.getHQNodeData?page={}&num=80&sort=symbol&asc=1&node=hs_a")
SINA_KLINE = ("https://quotes.sina.cn/cn/api/json_v2.php/"
              "CN_MarketDataService.getKLineData?symbol={}&scale=240&ma=no&datalen=130")
EM_KLINE = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
            "?secid={}&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56"
            "&klt=101&fqt=1&beg=20260801&end=20261211")

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def http_get(url, timeout=15, retries=4):
    """纯标准库 HTTP GET，带重试与退避。返回 str，失败抛异常。"""
    last = ""
    for a in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                txt = resp.read().decode("utf-8", "ignore").strip()
            if txt:
                return txt
            last = "empty response"
        except Exception as e:
            last = "{}: {}".format(type(e).__name__, str(e)[:60])
        time.sleep(0.6 * (a + 1))
    raise RuntimeError(last)


def detect_egress_ip():
    """检测出口公网IP与归属地，用于判断境外IP是否被数据源限流。"""
    info = {"ip": "unknown", "country": "unknown"}
    for url in ["https://myip.ipip.net", "https://ipinfo.io/json"]:
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=10) as resp:
                txt = resp.read().decode("utf-8", "ignore").strip()
            if "ipinfo.io" in url:
                d = json.loads(txt)
                info = {"ip": d.get("ip", "unknown"), "country": d.get("country", "unknown")}
            else:
                info["ip"] = txt[:120]
            break
        except Exception:
            continue
    return info


def board_of(sym):
    num = sym[2:] if sym[:2] in ("sh", "sz") else sym
    if sym.startswith("sh") and num.startswith(("600", "601", "603", "605")):
        return "沪主板"
    if sym.startswith("sz") and num.startswith(("000", "001", "002", "003")):
        return "深主板"
    if sym.startswith("sz") and num.startswith(("300", "301")):
        return "创业板"
    return None


def fetch_codes(max_pages=12, need=2000):
    codes = []
    err = ""
    for page in range(1, max_pages + 1):
        try:
            arr = json.loads(http_get(SINA_LIST.format(page), retries=3))
            if not arr:
                continue
            for it in arr:
                sym = it.get("symbol", "")
                nm = it.get("name", "")
                b = board_of(sym)
                if b and "ST" not in nm.upper():
                    codes.append((sym, nm, b))
            if len(codes) >= need:
                break
            time.sleep(0.15)
        except Exception as e:
            err = str(e)[:80]
    if not codes:
        raise RuntimeError("列表接口失败: " + err)
    return codes


def fetch_kline(sym):
    """优先新浪，失败降级东财。返回 [{d,o,c,v}]。"""
    try:
        arr = json.loads(http_get(SINA_KLINE.format(sym), retries=3))
        return [{"d": x["day"][:10], "o": float(x["open"]),
                 "c": float(x["close"]), "h": float(x["high"]),
                 "l": float(x["low"]), "v": float(x["volume"])} for x in arr], "sina"
    except Exception:
        secid = ("1." if sym.startswith("sh") else "0.") + sym[2:]
        arr = json.loads(http_get(EM_KLINE.format(secid), retries=3))
        data = arr["data"]["klines"]
        bars = []
        for ln in data:
            p = ln.split(",")
            bars.append({"d": p[0], "o": float(p[1]), "c": float(p[2]),
                         "h": float(p[3]), "l": float(p[4]), "v": float(p[5])})
        return bars, "eastmoney"


def backtest_one(bars, n=3, ratio=1.5, start="2026-10-01", end="2026-12-08"):
    ratios = [None] * len(bars)
    for i in range(5, len(bars)):
        avg = sum(bars[j]["v"] for j in range(i - 5, i)) / 5.0
        ratios[i] = bars[i]["v"] / avg if avg > 0 else None
    last_i = len(bars) - 1
    out = []
    for t in range(n, last_i - 2):
        d = bars[t]["d"]
        if not (start <= d <= end):
            continue
        if not all(ratios[k] is not None and ratios[k] >= ratio for k in range(t - n + 1, t + 1)):
            continue
        buy = bars[t + 1]["o"]
        if buy <= 0:
            continue
        if bars[t + 1]["h"] == bars[t + 1]["l"] == bars[t + 1]["o"]:
            continue
        r1 = (bars[t + 2]["c"] - buy) / buy
        r2 = (bars[t + 3]["c"] - buy) / buy
        out.append((round(r1 * 100, 2), round(r2 * 100, 2)))
    return out


def run(mode="verify"):
    checks = {"timestamp": datetime.now().isoformat(timespec="seconds"),
              "python": sys.version.split()[0],
              "platform": sys.platform,
              "mode": mode,
              "host": os.uname().nodename if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", "unknown")}
    checks["egress_ip"] = detect_egress_ip()
    signals = []
    src_count = {"sina": 0, "eastmoney": 0}
    kline_ok = kline_fail = 0

    try:
        codes = fetch_codes(max_pages=12 if mode == "verify" else 60,
                            need=60 if mode == "verify" else 5000)
        checks["list_api"] = "OK"
        checks["list_count"] = len(codes)
    except Exception as e:
        checks["list_api"] = "FAIL: " + str(e)[:100]
        codes = []

    sample = codes[:40] if mode == "verify" else codes
    for sym, nm, b in sample:
        try:
            bars, src = fetch_kline(sym)
            src_count[src] = src_count.get(src, 0) + 1
            kline_ok += 1
            for r1, r2 in backtest_one(bars):
                signals.append((sym, nm, b, r1, r2))
        except Exception:
            kline_fail += 1
        time.sleep(0.06)

    checks["kline_api"] = "OK" if kline_ok > 0 else "FAIL"
    checks["kline_ok"] = kline_ok
    checks["kline_fail"] = kline_fail
    checks["source_split"] = src_count
    checks["signals"] = len(signals)
    if signals:
        checks["win_d1"] = round(sum(1 for x in signals if x[3] > 0) / len(signals) * 100, 1)
        checks["win_d2"] = round(sum(1 for x in signals if x[4] > 0) / len(signals) * 100, 1)
        checks["avg_d1"] = round(sum(x[3] for x in signals) / len(signals), 2)
        checks["avg_d2"] = round(sum(x[4] for x in signals) / len(signals), 2)
    else:
        checks["win_d1"] = checks["win_d2"] = None
        checks["avg_d1"] = checks["avg_d2"] = None

    try:
        with open(RESULT_PATH, "w", encoding="utf-8") as f:
            json.dump(checks, f, ensure_ascii=False, indent=1)
        checks["file_write"] = "OK"
    except Exception as e:
        checks["file_write"] = "FAIL: " + str(e)[:80]

    ok = (checks.get("list_api") == "OK" and checks.get("kline_api") == "OK"
          and checks.get("file_write") == "OK")
    checks["overall"] = "PASS" if ok else "FAIL"

    md = ["# SCF 云函数回测报告", "",
          "- 结论：**{}**".format(checks["overall"]),
          "- 时间：{}".format(checks["timestamp"]),
          "- 平台：{} / host {}".format(checks["platform"], checks["host"]),
          "- Python：{}".format(checks["python"]), "",
          "| 检查项 | 结果 |", "|---|---|",
          "| 列表接口 | {} |".format(checks.get("list_api")),
          "| 日K接口 | {}（成功{} 失败{}，来源{}）|".format(
              checks.get("kline_api"), checks.get("kline_ok", 0),
              checks.get("kline_fail", 0), checks.get("source_split")),
          "| 文件写入 | {} |".format(checks.get("file_write")), "",
          "## 回测结果", "",
          "- 信号数：{}".format(checks["signals"]),
          "- 第五日胜率：{}%".format(checks["win_d1"]),
          "- 第六日胜率：{}%".format(checks["win_d2"]),
          "- 第六日均收益：{}%".format(checks["avg_d2"])]
    try:
        with open(REPORT_PATH, "w", encoding="utf-8") as f:
            f.write("\n".join(md))
    except Exception:
        pass
    print(json.dumps(checks, ensure_ascii=False, indent=1))
    return checks


def main_handler(event, context):
    """腾讯云 SCF 入口。"""
    if event is None:
        event = {}
    mode = event.get("mode", "verify") if isinstance(event, dict) else "verify"
    if mode not in ("verify", "full"):
        mode = "verify"
    return run(mode)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "verify"
    run(mode)
