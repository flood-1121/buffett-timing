"""巴菲特建仓时机模拟 — 数据管线（A1 部署版，2026-12-11 自空间管线移植）。

每天（及手动）运行一次：抓取六个维度的最新金融数据，按公开口径打分，
输出 data/dashboard_data.json 供 server.py /api/data 读取。
与空间版差异：Yahoo 改 curl chart API（无 yfinance）；FRED 直连成功回写
缓存；抓取失败回退支持从种子扁平 indicators 重构。评分口径不变。

六维（权重）：
  D1 巴菲特指标（美联储口径，总市值/GDP）25% — 分数 = 100 − 全历史百分位
  D2 CAPE（席勒）20% — 分数 = 100 − 1881 年以来百分位
  D3 超额 CAPE 收益率（1/CAPE − 10 年 TIPS 实际收益率）15% — 绝对阈值映射
  D4 恐慌与错杀（SPY 距历史高点回撤 + VIX）15% — 两子项平均
  D5 伯克希尔行为（berkshire.json 人工维护，季度更新）15%
  D6 信用压力（ICE BofA 高收益债 OAS）10% — 绝对阈值映射

任一抓取失败 → 沿用上次 dashboard_data.json 的对应值并标 stale=true，
全部失败也保证产出完整 JSON（fail-soft），失败项在顶层 warnings 里列明。
"""
import json, os, re, subprocess, sys
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
OUT = os.path.join(DATA, "dashboard_data.json")
HIST = os.path.join(DATA, "score_history.json")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def curl(url, timeout=50, retries=2, headers=None):
    last = None
    cmd = ["curl", "-sL", "--max-time", str(timeout), "-A", UA]
    for h in (headers or []):
        cmd += ["-H", h]
    cmd.append(url)
    for _ in range(retries + 1):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 15)
            if r.returncode == 0 and r.stdout:
                return r.stdout
            last = RuntimeError(f"curl rc={r.returncode} url={url}")
        except Exception as e:
            last = e
    raise last


_FRED_CACHE = None


def _fred_cache():
    global _FRED_CACHE
    if _FRED_CACHE is None:
        p = os.path.join(DATA, "fred_cache.json")
        try:
            _FRED_CACHE = json.load(open(p))
        except Exception:
            _FRED_CACHE = {}
    return _FRED_CACHE


def _treasury_latest(curve_type, col_name):
    """从美国财政部官方每日 CSV 获取最新利率值（替代本机被限流的 FRED）。"""
    import csv, io
    year = datetime.now(timezone.utc).year
    last_err = None
    for y in (year, year - 1):
        url = (
            f"https://home.treasury.gov/resource-center/data-chart-center/"
            f"interest-rates/daily-treasury-rates.csv/{y}/all"
            f"?type={curve_type}&field_tdr_date_value={y}&page&_format=csv"
        )
        try:
            txt = curl(url, timeout=25, retries=1)
            reader = csv.DictReader(io.StringIO(txt))
            for row in reader:
                raw_date = (row.get("Date") or "").strip()
                raw_val = (row.get(col_name) or "").strip()
                if not raw_date or not raw_val:
                    continue
                d = datetime.strptime(raw_date, "%m/%d/%Y").strftime("%Y-%m-%d")
                return float(raw_val), d
            last_err = RuntimeError(f"Treasury {curve_type} missing col {col_name}")
        except Exception as e:
            last_err = e
    raise last_err


def _tradingview_hy_oas():
    """从 TradingView FRED:BAMLH0A0HYM2 页面提取 ICE BofA 高收益债 OAS 最新值。"""
    html = curl("https://www.tradingview.com/symbols/FRED-BAMLH0A0HYM2/", timeout=25, retries=1)
    m = re.search(
        r'"daily_bar"\s*:\s*\{[^}]*"close"\s*:\s*"([\d.]+)"[^}]*"time"\s*:\s*"?(\d+)"?',
        html,
    )
    if m:
        v = float(m.group(1))
        d = datetime.fromtimestamp(int(m.group(2)), tz=timezone.utc).strftime("%Y-%m-%d")
        return v, d
    mj = re.search(
        r'"@type"\s*:\s*"Offer"\s*,\s*"price"\s*:\s*"([\d.]+)"[^}]*"priceValidUntil"\s*:\s*"(\d{4}-\d{2}-\d{2})',
        html,
    )
    if mj:
        return float(mj.group(1)), mj.group(2)
    raise RuntimeError("TradingView HY OAS not parsed")


def _update_fred_cache(series_id, d, v):
    try:
        from datetime import date as _d2
        cache = _fred_cache()
        cache[series_id] = {"date": d, "fetched_at": _d2.today().isoformat(), "value": v}
        with open(os.path.join(DATA, "fred_cache.json"), "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception:
        pass


def fred_latest(series_id, min_rows=2, cosd=None):
    """获取 FRED 序列最新值。因本机出口被 fred.stlouisfed.org WAF 限流，
    优先使用官方/镜像替代源（财政部 CSV、TradingView），成功即回写缓存；
    其次读 10 天内有效缓存；最后才尝试一次短超时 FRED 直连。"""
    from datetime import date as _date
    alt_map = {
        "DGS10": lambda: _treasury_latest("daily_treasury_yield_curve", "10 Yr"),
        "DFII10": lambda: _treasury_latest("daily_treasury_real_yield_curve", "10 YR"),
        "DTB3": lambda: _treasury_latest("daily_treasury_bill_rates", "13 WEEKS BANK DISCOUNT"),
        "BAMLH0A0HYM2": _tradingview_hy_oas,
    }
    if series_id in alt_map:
        try:
            v, d = alt_map[series_id]()
            _update_fred_cache(series_id, d, v)
            return v, d
        except Exception:
            pass

    ent = _fred_cache().get(series_id)
    if ent and ent.get("value") is not None:
        try:
            age = (_date.today() - _date.fromisoformat(ent["fetched_at"])).days
        except Exception:
            age = 999
        if age <= 10:
            return float(ent["value"]), ent["date"]
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    if cosd:
        url += f"&cosd={cosd}"
    txt = curl(url, timeout=15, retries=0)
    rows = []
    for line in txt.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) == 2 and parts[1] not in (".", ""):
            try:
                rows.append((parts[0], float(parts[1])))
            except ValueError:
                pass
    if len(rows) < min_rows:
        raise RuntimeError(f"FRED {series_id} too few rows")
    d, v = rows[-1]
    _update_fred_cache(series_id, d, v)
    return v, d


def interp(x, pts):
    """分段线性插值打分，pts=[(x,score),...] 按 x 升序，端点外钳制。"""
    if x <= pts[0][0]:
        return float(pts[0][1])
    if x >= pts[-1][0]:
        return float(pts[-1][1])
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            return float(y0 + (y1 - y0) * (x - x0) / (x1 - x0))
    return float(pts[-1][1])


def fetch_thetrading_tools():
    """CAPE 与巴菲特指标（thetrading.tools，数据分别源于 Shiller 与美联储 Z.1/BEA）。"""
    out = {}
    html = curl("https://www.thetrading.tools/shiller-cape")
    m = re.search(r"Shiller CAPE is ([\d.]+)×|CAPE (?:reads|is) ([\d.]+)", html)
    if not m:
        m = re.search(r"(\d\d\.\d)× \(November 2026\)|(\d\d\.\d)×", html)
    cape = None
    for g in (m.groups() if m else []):
        if g:
            cape = float(g)
            break
    mp = re.search(r"([\d.]+)th percentile since 1881", html)
    if cape is None:
        raise RuntimeError("CAPE value not parsed")
    out["cape"] = cape
    out["cape_percentile"] = float(mp.group(1)) if mp else None

    html2 = curl("https://www.thetrading.tools/manuals/buffett-indicator")
    me = re.search(r"market-close estimate is ([\d.]+)%|estimate:?\s*<[^>]*>([\d.]+)%", html2)
    if not me:
        me = re.search(r"\b(2\d\d)% as of|estimate is ([\d.]+)%", html2)
    est = None
    if me:
        for g in me.groups():
            if g:
                est = float(g)
                break
    mq = re.search(r"quarter-end reading is ([\d.]+)%|last quarter-end reading is ([\d.]+)%", html2)
    qe = None
    if mq:
        for g in mq.groups():
            if g:
                qe = float(g)
                break
    mpct = re.search(r"in the ([\d.]+)th percentile", html2)
    if est is None and qe is None:
        raise RuntimeError("Buffett indicator not parsed")
    out["buffett_est"] = est
    out["buffett_quarter_end"] = qe
    out["buffett_percentile"] = float(mpct.group(1)) if mpct else None
    return out


def fetch_clay():
    html = curl("https://totalmarketindex.com/buffett-indicator.html")
    m = re.search(r"Buffett Indicator: US Stock Market Cap to GDP ([\d.]+)% \(([^)]+)\)", html)
    if not m:
        m = re.search(r"([\d.]+)% \(([A-Z][a-z]{2} \d{1,2}, 202\d)\)", html)
    if not m:
        raise RuntimeError("Clay value not parsed")
    return float(m.group(1)), m.group(2)


def _yahoo_chart(symbol, range_):
    """Yahoo chart API via curl（A1 无 yfinance，2026-12-11 移植适配）。
    返回 (closes, last_date_str)。closes 为去 None 的收盘价列表（未复权，
    与原 yfinance auto_adjust 口径略有差异：SPY 分红使复权高点略低，
    回撤幅度差异 <0.5pp，D4 分数影响可忽略，已披露）。"""
    import urllib.parse
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol, safe="")
           + f"?range={range_}&interval=1d")
    data = json.loads(curl(url, timeout=30, retries=1, headers=["Accept: application/json"]))
    result = data["chart"]["result"][0]
    ts = result["timestamp"]
    closes_raw = result["indicators"]["quote"][0]["close"]
    pairs = [(t, c) for t, c in zip(ts, closes_raw) if c is not None]
    if not pairs:
        raise RuntimeError(f"Yahoo {symbol} empty")
    meta = result.get("meta", {})
    gmtoffset = meta.get("gmtoffset", -5 * 3600)
    last_date = datetime.fromtimestamp(
        pairs[-1][0] + gmtoffset, tz=timezone.utc).strftime("%Y-%m-%d")
    closes = [float(c) for _, c in pairs]
    # Yahoo 盘后常尚未把当日收盘写进 daily bar（close 为 None），
    # 但 meta.regularMarketPrice / regularMarketTime 已是最新收盘价。
    rmp = meta.get("regularMarketPrice")
    rmt = meta.get("regularMarketTime")
    if rmp is not None and rmt:
        rm_date = datetime.fromtimestamp(
            rmt + gmtoffset, tz=timezone.utc).strftime("%Y-%m-%d")
        if rm_date > last_date:
            closes.append(float(rmp))
            last_date = rm_date
    return closes, last_date


def fetch_yahoo():
    closes, as_of = _yahoo_chart("SPY", "3y")
    last, ath = closes[-1], max(closes)
    dd = last / ath - 1.0
    vix_closes, _ = _yahoo_chart("^VIX", "5d")
    return {"spy_close": round(last, 2), "spy_ath_close": round(ath, 2),
            "spy_drawdown_pct": round(dd * 100, 2),
            "vix": round(vix_closes[-1], 2), "as_of": as_of}


def stage_of(score):
    if score < 20:
        return ("极度高估 · 囤积现金期",
                "按巴菲特的历史标尺，当前是净卖出、把现金停在短债里等待的阶段，不是建仓阶段。")
    if score < 40:
        return ("偏贵 · 观望等待期",
                "估值仍在历史高位区，巴菲特式做法是继续等待，只对个别被错杀的标的精选出手。")
    if score < 60:
        return ("中性 · 精选建仓期",
                "整体估值回到中性区，可以按个股价值精选建仓，但还不到全面加仓的环境。")
    if score < 80:
        return ("便宜 · 积极建仓期",
                "多维指标进入历史便宜区，巴菲特历史上在此区间持续买入优质公司。")
    return ("恐慌错杀 · 大举建仓期",
            "估值与恐慌程度同时进入历史极端区——这是 1974、2008–09 年那种十年一遇的大举建仓窗口。")


def main():
    os.makedirs(DATA, exist_ok=True)
    prev = {}
    if os.path.exists(OUT):
        try:
            prev = json.load(open(OUT))
        except Exception:
            prev = {}
    prev_ind = prev.get("indicators", {})
    warnings = []
    ind = {}

    def prev_source(key):
        """上次各数据源的原始 dict。优先读 payload 里自存的 _source_state；
        种子数据（空间导入）没有该字段时，从扁平 indicators 重构
        （2026-12-11 A1 移植适配，否则抓取失败回退失效、分数塌陷）。"""
        state = prev.get("_source_state") or {}
        if isinstance(state.get(key), dict):
            return dict(state[key])
        p, asof = prev_ind, prev.get("data_as_of")
        spy, dd = p.get("spy_close"), p.get("spy_drawdown_pct")
        ath = round(spy / (1 + dd / 100.0), 2) if spy and dd is not None else None
        table = {
            "thetrading_tools": {"cape": p.get("cape"),
                                 "cape_percentile": p.get("cape_percentile"),
                                 "buffett_est": p.get("buffett_indicator_fed_pct"),
                                 "buffett_quarter_end": p.get("buffett_indicator_fed_quarter_end_pct"),
                                 "buffett_percentile": p.get("buffett_indicator_percentile")},
            "clay": {"value": p.get("buffett_indicator_clay_pct"),
                     "date": p.get("buffett_indicator_clay_date")},
            "hy_oas": {"value": p.get("hy_oas_pct"), "date": asof},
            "tips10y": {"value": p.get("tips_10y_pct"), "date": asof},
            "dgs10": {"value": p.get("treasury_10y_pct"), "date": asof},
            "tbill3m": {"value": p.get("tbill_3m_pct"), "date": asof},
            "yahoo": {"spy_close": spy, "spy_ath_close": ath,
                      "spy_drawdown_pct": dd, "vix": p.get("vix"),
                      "as_of": asof},
        }
        d = table.get(key)
        if d and any(v is not None for v in d.values()):
            return d
        return None

    def keep(key, fetch_fn):
        try:
            ind[key] = fetch_fn()
            ind[key]["stale"] = False
        except Exception as e:
            warnings.append(f"{key}: {repr(e)[:100]}")
            fallback = prev_source(key)
            if fallback is not None:
                ind[key] = fallback
                ind[key]["stale"] = True
            else:
                ind[key] = {"stale": True, "missing": True}

    keep("thetrading_tools", fetch_thetrading_tools)
    keep("clay", lambda: dict(zip(("value", "date"), fetch_clay())))
    keep("hy_oas", lambda: dict(zip(("value", "date"), fred_latest("BAMLH0A0HYM2"))))
    keep("tips10y", lambda: dict(zip(("value", "date"), fred_latest("DFII10", cosd="2024-01-01"))))
    keep("dgs10", lambda: dict(zip(("value", "date"), fred_latest("DGS10", cosd="2024-01-01"))))
    keep("tbill3m", lambda: dict(zip(("value", "date"), fred_latest("DTB3", cosd="2024-01-01"))))
    keep("yahoo", fetch_yahoo)

    tt = ind.get("thetrading_tools", {})
    cape = tt.get("cape")
    cape_pct = tt.get("cape_percentile")
    bi_est = tt.get("buffett_est") or tt.get("buffett_quarter_end")
    bi_pct = tt.get("buffett_percentile")
    tips = ind.get("tips10y", {}).get("value")
    yh = ind.get("yahoo", {})
    hy = ind.get("hy_oas", {}).get("value")

    berk = json.load(open(os.path.join(BASE, "berkshire.json")))
    episodes = json.load(open(os.path.join(BASE, "episodes.json")))

    dims = []
    # D1 巴菲特指标：百分位打分
    if bi_pct is not None:
        d1 = max(0.0, 100.0 - bi_pct)
        d1_note = f"美联储口径 {bi_est}%（季末 {tt.get('buffett_quarter_end')}%），处于有记录以来第 {bi_pct} 百分位"
    elif bi_est is not None:
        d1 = interp(bi_est, [(80, 95), (110, 75), (140, 50), (170, 30), (200, 15), (230, 6), (260, 2)])
        d1_note = f"美联储口径 {bi_est}%（百分位抓取失败，按绝对阈值映射）"
    else:
        d1, d1_note = 0.0, "数据缺失"
    dims.append({"key": "D1", "name": "整体估值 · 巴菲特指标", "weight": 25,
                 "score": round(d1, 1), "note": d1_note,
                 "source": "美联储 Z.1 + BEA，经 thetrading.tools 汇总；Clay 全市场口径交叉核对"})

    # D2 CAPE
    if cape_pct is not None:
        d2 = max(0.0, 100.0 - cape_pct)
        d2_note = f"CAPE {cape}，1881 年以来第 {cape_pct} 百分位（历史中位 ≈16.6）"
    elif cape is not None:
        d2 = interp(cape, [(8, 97), (13, 86), (17, 65), (21, 50), (25, 35), (30, 20), (35, 10), (40, 4), (44, 2)])
        d2_note = f"CAPE {cape}（百分位抓取失败，按绝对阈值映射）"
    else:
        d2, d2_note = 0.0, "数据缺失"
    dims.append({"key": "D2", "name": "整体估值 · CAPE 席勒市盈率", "weight": 20,
                 "score": round(d2, 1), "note": d2_note, "source": "Robert Shiller 数据集，经 thetrading.tools 汇总"})

    # D3 超额 CAPE 收益率
    excess = None
    if cape and tips is not None:
        excess = round(100.0 / cape - tips, 2)
        d3 = interp(excess, [(-2, 5), (-1, 15), (0, 30), (1, 45), (2, 65), (3, 85), (4, 100)])
        d3_note = f"CAPE 盈利收益率 {round(100.0/cape,2)}% − 10 年 TIPS 实际收益率 {tips}% = {excess}%"
    else:
        d3, d3_note = 0.0, "数据缺失"
    dims.append({"key": "D3", "name": "相对债券 · 超额盈利收益率", "weight": 15,
                 "score": round(d3, 1), "note": d3_note,
                 "source": "Shiller CAPE + FRED DFII10（10 年 TIPS 恒定期限实际收益率）"})

    # D4 恐慌与错杀
    dd = yh.get("spy_drawdown_pct")
    vix = yh.get("vix")
    if dd is not None and vix is not None:
        dd_score = interp(dd, [(-55, 100), (-40, 92), (-30, 80), (-20, 55), (-10, 30), (0, 5)])
        vix_score = interp(vix, [(12, 2), (14, 5), (18, 15), (25, 40), (30, 60), (40, 85), (50, 100)])
        d4 = (dd_score + vix_score) / 2
        d4_note = f"SPY 距历史高点 {dd}%（收盘 {yh.get('spy_close')} / 高点 {yh.get('spy_ath_close')}），VIX {vix}"
    else:
        d4, d4_note = 0.0, "数据缺失"
    dims.append({"key": "D4", "name": "恐慌与错杀程度", "weight": 15,
                 "score": round(d4, 1), "note": d4_note, "source": "Yahoo Finance（SPY、^VIX）"})

    # D5 伯克希尔行为（人工维护）
    d5 = float(berk["behavior_score"])
    dims.append({"key": "D5", "name": "伯克希尔实际行为", "weight": 15,
                 "score": d5,
                 "note": f"现金及短债 ${berk['cash_and_treasuries_bn']}B（{berk['as_of']}）；{berk['net_seller_quarters']}；{berk['buyback_note']}",
                 "source": berk["source"] + "（季度更新）"})

    # D6 信用压力
    if hy is not None:
        d6 = interp(hy, [(2.5, 5), (3.0, 8), (3.5, 14), (4.0, 25), (5.0, 45), (6.0, 60), (8.0, 80), (10.0, 95)])
        d6_note = f"高收益债 OAS {hy}%（{ind['hy_oas'].get('date')}）；利差越宽 = 信用市场越恐慌、错杀越多"
    else:
        d6, d6_note = 0.0, "数据缺失"
    dims.append({"key": "D6", "name": "信用压力 · 高收益债利差", "weight": 10,
                 "score": round(d6, 1), "note": d6_note, "source": "FRED BAMLH0A0HYM2（ICE BofA 美国高收益指数 OAS）"})

    total = round(sum(d["score"] * d["weight"] for d in dims) / 100.0, 1)
    stage, verdict = stage_of(total)

    now_cst = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "generated_at": now_cst.strftime("%Y-%m-%d %H:%M CST"),
        "data_as_of": max(
            [dt for dt in (
                yh.get("as_of"),
                ind.get("tips10y", {}).get("date"),
                ind.get("dgs10", {}).get("date"),
                ind.get("tbill3m", {}).get("date"),
                ind.get("hy_oas", {}).get("date"),
            ) if dt and re.match(r"^\d{4}-\d{2}-\d{2}$", str(dt))],
            default=now_cst.strftime("%Y-%m-%d"),
        ),
        "composite_score": total,
        "stage": stage,
        "verdict": verdict,
        "dimensions": dims,
        "indicators": {
            "buffett_indicator_fed_pct": bi_est,
            "buffett_indicator_fed_quarter_end_pct": tt.get("buffett_quarter_end"),
            "buffett_indicator_percentile": bi_pct,
            "buffett_indicator_clay_pct": ind.get("clay", {}).get("value"),
            "buffett_indicator_clay_date": ind.get("clay", {}).get("date"),
            "cape": cape,
            "cape_percentile": cape_pct,
            "excess_cape_yield_pct": excess,
            "tips_10y_pct": tips,
            "treasury_10y_pct": ind.get("dgs10", {}).get("value"),
            "tbill_3m_pct": ind.get("tbill3m", {}).get("value"),
            "hy_oas_pct": hy,
            "spy_close": yh.get("spy_close"),
            "spy_drawdown_pct": dd,
            "vix": vix,
        },
        "berkshire": berk,
        "episodes": episodes["episodes"],
        "episode_note": episodes["note"],
        "sources": episodes["sources"],
        "methodology": [
            "评分 0–100：越高越像「巴菲特会大举建仓」的环境。0–20 极度高估·囤积现金期；20–40 偏贵·观望等待期；40–60 中性·精选建仓期；60–80 便宜·积极建仓期；80–100 恐慌错杀·大举建仓期。",
            "D1/D2 用全历史百分位打分（分数 = 100 − 百分位），口径自校准；D1 为美联储 Z.1 企业股票市值/GDP 口径，与历史事件表中常用的 Wilshire 口径数值不同（美联储口径系统性更高），两者不可直接混比。",
            "D3 检验巴菲特 2017 年的框架：估值必须相对利率看——超额盈利收益率越厚，股票相对债券越便宜。",
            "D5 是伯克希尔的「显示性偏好」：它自己的现金水位与买卖方向，比任何指标都更直接地代表这套纪律的当前判断；该维由财报人工维护、季度更新，其余五维每天自动抓取。",
            "本模型是启发式模拟，不是巴菲特本人的判断，更不是投资建议；2020 年 3 月就是模型与本人行为背离的实例（见历史事件表）。",
        ],
        "warnings": warnings,
        "stale_fields": [k for k, v in ind.items() if v.get("stale")],
        # 内部字段：各数据源原始值，供下次抓取失败时精确回退；页面忽略
        "_source_state": {k: {kk: vv for kk, vv in v.items()
                              if kk not in ("stale", "missing")}
                          for k, v in ind.items()},
    }
    json.dump(payload, open(OUT, "w"), ensure_ascii=False, indent=1)

    hist = []
    if os.path.exists(HIST):
        try:
            hist = json.load(open(HIST))
        except Exception:
            hist = []
    today = now_cst.strftime("%Y-%m-%d")
    hist = [h for h in hist if h["date"] != today]
    hist.append({"date": today, "score": total, "stage": stage})
    hist.sort(key=lambda h: h["date"])
    json.dump(hist[-104:], open(HIST, "w"), ensure_ascii=False, indent=1)
    payload["score_history"] = hist[-104:]
    json.dump(payload, open(OUT, "w"), ensure_ascii=False, indent=1)

    print(f"OK composite={total} stage={stage} warnings={warnings} stale={payload['stale_fields']}")
    for d in dims:
        print(f"  {d['key']} {d['score']} (w{d['weight']}) {d['note']}")


if __name__ == "__main__":
    main()
