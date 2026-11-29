#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
股票数据后端服务
使用 akshare 提供股票数据 API
"""

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import os
# 禁用代理，避免请求东方财富/新浪时走代理超时
os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)
os.environ.pop("http_proxy", None)
os.environ.pop("https_proxy", None)
os.environ["NO_PROXY"] = "*"
import akshare as ak
from Ashare import get_price as ashare_get_price
from typing import Optional, List, Dict, Any
import uvicorn
from datetime import datetime
import time
import bisect
import threading
import pandas as pd

app = FastAPI(title="股票数据API", version="1.0.0")

# 允许跨域
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# 页面不允许浏览器缓存：改了前端刷新就能看到，避免"后台更新了但页面还是旧的"
@app.middleware("http")
async def no_cache_html(request, call_next):
    resp = await call_next(request)
    path = request.url.path
    if path.endswith(".html") or path.endswith(".js") or path.endswith(".css") or path == "/":
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp

# 缓存股票列表
_stock_list_cache = None
_etf_list_cache = None
_bond_list_cache = None
_index_list_cache = None
_list_cache_time = None

# 缓存训练股票池
_train_pool_cache = None
_train_pool_cache_time = None

# 数据源失败计数，连续失败超过阈值则临时跳过该数据源
_source_fails = {}  # source_name -> fail_count
_SOURCE_FAIL_THRESHOLD = 2  # 连续失败2次就跳过

def _source_ok(name):
    """检查数据源是否可用（未连续失败超过阈值）"""
    return _source_fails.get(name, 0) < _SOURCE_FAIL_THRESHOLD

def _source_success(name):
    _source_fails[name] = 0

def _source_fail(name):
    _source_fails[name] = _source_fails.get(name, 0) + 1

# 内置常用ETF列表（作为后备）
BUILTIN_ETFS = [
    # AI/科技主线
    ("159819", "人工智能ETF"),
    ("159792", "芯片ETF"),
    ("562880", "科创芯片ETF"),
    ("512720", "计算机ETF"),
    ("515880", "通信ETF"),
    ("513180", "恒生科技ETF"),
    ("562500", "机器人ETF"),
    ("515230", "软件ETF"),
    ("512980", "传媒ETF"),
    # 新能源
    ("516160", "新能源ETF"),
    ("515790", "光伏ETF"),
    ("515030", "新能源车ETF"),
    ("159755", "电池ETF"),
    # 消费
    ("512690", "酒ETF"),
    ("159928", "消费ETF"),
    ("159996", "家电ETF"),
    ("515170", "食品饮料ETF"),
    # 医药
    ("159992", "创新药ETF"),
    ("512170", "医疗ETF"),
    # 周期
    ("512400", "有色金属ETF"),
    ("515220", "煤炭ETF"),
    ("512800", "银行ETF"),
    ("512880", "证券ETF"),
    ("515210", "钢铁ETF"),
    ("512200", "房地产ETF"),
    # 国防/资源
    ("512660", "军工ETF"),
    ("159611", "电力ETF"),
    ("516150", "稀土ETF"),
    ("159870", "化工ETF"),
    # 宽基指数
    ("510050", "上证50ETF"),
    ("510300", "沪深300ETF"),
    ("588000", "科创50ETF"),
    ("159915", "创业板ETF"),
    # 更多常用ETF
    ("159919", "沪深300ETF"),
    ("510500", "中证500ETF"),
    ("159922", "500ETF"),
    ("513500", "纳指ETF"),
    ("513100", "纳指ETF"),
    ("159985", "沪深300ETF"),
    ("518880", "黄金ETF"),
    ("159937", "黄金ETF"),
]


BUILTIN_INDICES = [
    ("000001", "上证指数", "1"),
    ("399001", "深证成指", "0"),
    ("399006", "创业板指", "0"),
    ("000300", "沪深300", "1"),
    ("000905", "中证500", "1"),
    ("000852", "中证1000", "1"),
    ("000016", "上证50", "1"),
    ("399303", "国证2000", "0"),
    ("000688", "科创50", "1"),
]


_list_refreshing = False


def _refresh_symbols():
    """真正去拉取列表（慢，含多次网络请求）——只在冷启动或后台刷新时调用"""
    global _stock_list_cache, _etf_list_cache, _bond_list_cache, _index_list_cache, _list_cache_time
    # A股列表
    try:
        _stock_list_cache = ak.stock_info_a_code_name()
        print(f"A股列表: {len(_stock_list_cache)}只")
    except Exception as e:
        print(f"获取A股列表失败: {e}")
        if _stock_list_cache is None:
            _stock_list_cache = pd.DataFrame(columns=["code", "name"])

    # ETF列表
    try:
        try:
            etf_list = ak.fund_etf_spot_em()
            if etf_list is not None and not etf_list.empty and "代码" in etf_list.columns:
                _etf_list_cache = etf_list[["代码", "名称"]].rename(columns={"代码": "code", "名称": "name"})
                print(f"ETF列表: {len(_etf_list_cache)}只")
            else:
                raise ValueError("ETF数据为空")
        except Exception as e1:
            print(f"东方财富ETF失败: {e1}")
            if _etf_list_cache is None:
                _etf_list_cache = pd.DataFrame(BUILTIN_ETFS, columns=["code", "name"])
    except Exception as e:
        print(f"获取ETF失败: {e}")
        if _etf_list_cache is None:
            _etf_list_cache = pd.DataFrame(BUILTIN_ETFS, columns=["code", "name"])

    # 可转债列表
    try:
        bond_df = ak.bond_zh_cov()
        if bond_df is not None and not bond_df.empty:
            code_col = [c for c in bond_df.columns if "代码" in c]
            name_col = [c for c in bond_df.columns if ("简称" in c or "名称" in c) and "正股" not in c]
            if code_col and name_col:
                _bond_list_cache = bond_df[[code_col[0], name_col[0]]].rename(
                    columns={code_col[0]: "code", name_col[0]: "name"})
                _bond_list_cache["code"] = _bond_list_cache["code"].astype(str).str.zfill(6)
                print(f"可转债列表: {len(_bond_list_cache)}只")
            else:
                _bond_list_cache = pd.DataFrame(columns=["code", "name"])
        else:
            _bond_list_cache = pd.DataFrame(columns=["code", "name"])
    except Exception as e:
        print(f"获取可转债失败: {e}")
        if _bond_list_cache is None:
            _bond_list_cache = pd.DataFrame(columns=["code", "name"])

    # 指数列表（内置）
    _index_list_cache = pd.DataFrame(
        [(c, n) for c, n, _ in BUILTIN_INDICES], columns=["code", "name"])

    _list_cache_time = datetime.now()


def _kick_refresh():
    """后台线程刷新列表，避免阻塞搜索请求"""
    global _list_refreshing
    if _list_refreshing:
        return

    def _run():
        global _list_refreshing
        _list_refreshing = True
        try:
            _refresh_symbols()
            print("股票列表后台刷新完成")
        except Exception as e:
            print(f"股票列表后台刷新失败: {e}")
        finally:
            _list_refreshing = False

    threading.Thread(target=_run, daemon=True).start()


def get_all_symbols() -> pd.DataFrame:
    """获取A股股票+ETF+可转债+指数列表（带缓存，过期后台刷新，不阻塞搜索）"""
    global _list_cache_time
    has_cache = _stock_list_cache is not None and not _stock_list_cache.empty
    stale = (_list_cache_time is None or
             (datetime.now() - _list_cache_time).total_seconds() > 1800)
    if stale:
        if not has_cache:
            # 冷启动：必须同步加载一次，否则搜索无数据
            try:
                _refresh_symbols()
            except Exception as e:
                print(f"股票列表加载失败: {e}")
        else:
            # 有旧数据：立即返回旧数据，后台悄悄更新
            _kick_refresh()

    dfs = []
    for cache in [_stock_list_cache, _etf_list_cache, _bond_list_cache, _index_list_cache]:
        if cache is not None and not cache.empty:
            dfs.append(cache)
    if not dfs:
        return pd.DataFrame(BUILTIN_ETFS, columns=["code", "name"])
    return pd.concat(dfs, ignore_index=True)


@app.get("/api/health")
def health():
    """健康检查"""
    return {"status": "ok", "timestamp": datetime.now().isoformat()}


@app.get("/api/search")
def search_stock(keyword: str = Query(..., description="搜索关键词")):
    """
    搜索股票/ETF
    返回格式与东方财富API兼容
    """
    keyword = keyword.strip()
    if not keyword:
        return {"QuotationCodeTable": {"Data": []}}

    try:
        stock_list = get_all_symbols()

        # 搜索匹配（regex=False：关键词里的括号等按普通字符处理，避免正则报错）
        mask = (stock_list["code"].astype(str).str.contains(keyword, case=False, na=False, regex=False) |
                stock_list["name"].astype(str).str.contains(keyword, case=False, na=False, regex=False))
        results = stock_list[mask].head(30)

        # 转换为东方财富格式
        index_codes = {c for c, _, _ in BUILTIN_INDICES}
        bond_codes = set()
        if _bond_list_cache is not None and not _bond_list_cache.empty:
            bond_codes = set(_bond_list_cache["code"].astype(str))
        data = []
        for _, row in results.iterrows():
            code = str(row["code"])
            name = row["name"]
            # 判断市场和secid
            if code in index_codes:
                idx_entry = next((c, n, m) for c, n, m in BUILTIN_INDICES if c == code)
                market = int(idx_entry[2])
                secid = f"{market}.{code}"
            elif code.startswith("6") or code.startswith("5"):
                market = 1
                secid = f"1.{code}"
            else:
                market = 0
                secid = f"0.{code}"

            data.append({
                "Name": name,
                "Code": code,
                "Market": market,
                "secid": secid,
                "Type": 14,
                "PinYin": ""
            })

        return {"QuotationCodeTable": {"Data": data}}

    except Exception as e:
        print(f"搜索失败: {e}")
        return {"QuotationCodeTable": {"Data": []}}


def resample_klines(df: pd.DataFrame, period: str) -> pd.DataFrame:
    """
    将日K数据转换为周K或月K
    period: 'W'=周K, 'M'=月K
    """
    if df is None or df.empty:
        return df

    df = df.copy()
    # 确保日期列是datetime类型
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
        df = df.set_index("date")

    # 定义聚合规则
    agg_rules = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum"
    }
    # 如果有成交额也求和
    if "amount" in df.columns:
        agg_rules["amount"] = "sum"

    # 映射周期参数（兼容新版本pandas）
    pd_period = period
    if period == "W":
        pd_period = "W"
    elif period == "M":
        pd_period = "ME"  # Month End

    # 按周期聚合
    resampled = df.resample(pd_period).agg(agg_rules)
    resampled = resampled.dropna(subset=["open", "high", "low", "close"])

    # 重置索引，恢复date列
    resampled = resampled.reset_index()

    # 计算涨跌幅等指标
    if len(resampled) > 0:
        resampled["change_pct"] = 0.0
        resampled["change_amt"] = 0.0
        resampled["amplitude"] = 0.0

        for i in range(1, len(resampled)):
            prev_close = resampled.iloc[i - 1]["close"]
            curr_close = resampled.iloc[i]["close"]
            curr_high = resampled.iloc[i]["high"]
            curr_low = resampled.iloc[i]["low"]

            resampled.at[resampled.index[i], "change_amt"] = curr_close - prev_close
            if prev_close != 0:
                resampled.at[resampled.index[i], "change_pct"] = (curr_close - prev_close) / prev_close * 100
            if prev_close != 0:
                resampled.at[resampled.index[i], "amplitude"] = (curr_high - curr_low) / prev_close * 100

    # 格式化日期
    resampled["date"] = resampled["date"].dt.strftime("%Y-%m-%d")

    return resampled


def apply_forward_adjust(df):
    """
    对不复权数据做前复权处理。
    检测除权日（开盘价相对前一日收盘价的跳空比例异常），计算复权因子。
    """
    if df is None or df.empty or len(df) < 2:
        return df

    df = df.copy().reset_index(drop=True)

    for col in ["open", "high", "low", "close"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # 从后往前累积复权因子
    factor = [1.0] * len(df)
    for i in range(len(df) - 1, 0, -1):
        prev_close = float(df.loc[i - 1, "close"])
        cur_open = float(df.loc[i, "open"])
        if prev_close <= 0:
            continue
        ratio = cur_open / prev_close
        # 除权特征：开盘/前收 跳空超过 8% 且不是正常涨跌停
        # 正常涨跌停的 ratio 在 [0.9, 1.1] 或 [0.8, 1.2] 范围内
        # ETF 分红通常导致 ratio < 0.97 的小幅跳空
        if ratio < 0.92:
            # 除权日，记录复权因子
            factor[i - 1] = factor[i] * ratio
        else:
            factor[i - 1] = factor[i]

    # 如果所有因子都是1，说明没有除权，直接返回
    if all(abs(f - 1.0) < 0.0001 for f in factor):
        return df

    # 应用复权因子（前复权：历史价格乘以因子）
    latest_factor = factor[-1]  # 最新的因子应该是1
    for i in range(len(df)):
        adj = factor[i] / latest_factor
        for col in ["open", "high", "low", "close"]:
            if col in df.columns:
                df.loc[i, col] = round(float(df.loc[i, col]) * adj, 4)

    return df


@app.get("/api/stock/kline")
def get_kline(
    secid: str = Query(..., description="证券ID，格式: 1.600000 或 0.000001"),
    klt: int = Query(101, description="K线类型: 101=日K, 102=周K, 103=月K"),
    fqt: int = Query(1, description="复权类型: 0=不复权, 1=前复权, 2=后复权"),
    beg: str = Query("0", description="开始日期，格式: 20200101"),
    end: str = Query("20500101", description="结束日期，格式: 20250101")
):
    """
    获取K线数据（支持股票和ETF，支持日/周/月K）
    返回格式与东方财富API兼容
    """
    try:
        # 解析secid
        if "." in secid:
            _, code = secid.split(".", 1)
        else:
            code = secid

        # 解析日期 - 获取日K数据时用更早的开始日期，方便周期转换
        start_date = beg if beg != "0" else "19900101"
        end_date = end

        adjust_map = {0: "", 1: "qfq", 2: "hfq"}
        adjust = adjust_map.get(fqt, "qfq")
        col_map_cn = {
            "日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
            "最低": "low", "成交量": "volume", "成交额": "amount",
            "振幅": "amplitude", "涨跌幅": "change_pct", "涨跌额": "change_amt", "换手率": "turnover"
        }

        df = None

        # 新浪优先（东方财富在当前网络环境下不可用）
        # 1. 新浪股票
        if df is None or df.empty:
            if _source_ok("sina_stock"):
                try:
                    symbol = (f"sh{code}" if code.startswith("6") else f"sz{code}") if len(code) == 6 else code
                    df = ak.stock_zh_a_daily(symbol=symbol, start_date=start_date, end_date=end_date, adjust=adjust)
                    if df is not None and not df.empty:
                        _source_success("sina_stock")
                    else:
                        df = None
                except Exception as e:
                    _source_fail("sina_stock")

        # 2. 新浪ETF
        if df is None or df.empty:
            if _source_ok("sina_etf"):
                try:
                    sina_symbol = f"sh{code}" if (code.startswith("5") or code.startswith("6")) else f"sz{code}"
                    df = ak.fund_etf_hist_sina(symbol=sina_symbol)
                    if df is not None and not df.empty:
                        col_map_en = {"date": "date", "open": "open", "high": "high", "low": "low", "close": "close", "volume": "volume"}
                        df = df.rename(columns={k: v for k, v in col_map_en.items() if k in df.columns})
                        if "date" in df.columns:
                            df["date"] = pd.to_datetime(df["date"])
                            df = df[(df["date"] >= pd.to_datetime(start_date)) & (df["date"] <= pd.to_datetime(end_date))]
                            df["date"] = df["date"].dt.strftime("%Y-%m-%d")
                        _source_success("sina_etf")
                    else:
                        df = None
                except Exception as e:
                    _source_fail("sina_etf")

        # 3. 东方财富股票（备用）
        if df is None or df.empty:
            if _source_ok("em_stock"):
                try:
                    df = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start_date, end_date=end_date, adjust=adjust)
                    if df is not None and not df.empty:
                        df = df.rename(columns={k: v for k, v in col_map_cn.items() if k in df.columns})
                        _source_success("em_stock")
                    else:
                        df = None
                except Exception as e:
                    _source_fail("em_stock")

        # 4. 东方财富ETF（备用）
        if df is None or df.empty:
            if _source_ok("em_etf"):
                try:
                    df = ak.fund_etf_hist_em(symbol=code, period="daily", start_date=start_date, end_date=end_date,
                                             adjust="qfq" if fqt == 1 else ("hfq" if fqt == 2 else ""))
                    if df is not None and not df.empty:
                        df = df.rename(columns={k: v for k, v in col_map_cn.items() if k in df.columns})
                        _source_success("em_etf")
                    else:
                        df = None
                except Exception as e:
                    _source_fail("em_etf")

        if df is None or df.empty:
            return {"data": None}

        # 前复权处理：如果请求前复权但数据源不支持，手动计算
        if fqt == 1 and df is not None and not df.empty:
            df = apply_forward_adjust(df)

        # 根据klt参数转换周期
        if klt == 102:
            # 周K
            df = resample_klines(df, "W")
        elif klt == 103:
            # 月K
            df = resample_klines(df, "M")

        # 确保日期列是字符串格式
        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")

        # 转换为东方财富格式
        klines = []
        prev_close_val = None
        for _, row in df.iterrows():
            # 格式: 日期,开盘,收盘,最高,最低,成交量,成交额,振幅,涨跌幅,涨跌额,换手率
            date_str = row.get("date", "")
            open_price = float(row.get("open", 0) or 0)
            close = float(row.get("close", 0) or 0)
            high = float(row.get("high", 0) or 0)
            low = float(row.get("low", 0) or 0)
            volume = int(row.get("volume", 0) or 0)
            turnover = float(row.get("amount", 0) or 0)

            # 计算其他指标
            if prev_close_val is None:
                prev_close_val = close

            change_pct = float(row.get("change_pct", 0) or 0)
            if change_pct == 0 and prev_close_val:
                change_pct = ((close - prev_close_val) / prev_close_val * 100)

            change_amt = float(row.get("change_amt", 0) or 0)
            if change_amt == 0:
                change_amt = close - prev_close_val

            amplitude = float(row.get("amplitude", 0) or 0)
            if amplitude == 0 and prev_close_val:
                amplitude = ((high - low) / prev_close_val * 100) if prev_close_val else 0

            turnover_rate = float(row.get("turnover", 0) or 0)

            klines.append(
                f"{date_str},{open_price:.4f},{close:.4f},{high:.4f},{low:.4f},"
                f"{int(volume)},{turnover:.2f},{amplitude:.2f},{change_pct:.2f},"
                f"{change_amt:.4f},{turnover_rate:.2f}"
            )
            prev_close_val = close

        # 构建返回数据
        return {
            "data": {
                "code": code,
                "market": 1 if code.startswith("6") else 0,
                "name": "",
                "decimal": 2,
                "dktotal": len(klines),
                "klines": klines
            }
        }

    except Exception as e:
        print(f"获取K线失败: {e}")
        return {"data": None}


@app.get("/api/stock/info")
def get_stock_info(secid: str = Query(..., description="证券ID")):
    """获取股票基础信息"""
    try:
        if "." in secid:
            _, code = secid.split(".", 1)
        else:
            code = secid

        # 雪球格式
        if code.startswith("6"):
            symbol = f"SH{code}"
        else:
            symbol = f"SZ{code}"

        df = ak.stock_individual_basic_info_xq(symbol=symbol)

        if df is not None and not df.empty:
            # 转换为字典
            info = df.set_index("item")["value"].to_dict()
            return {"data": info}

        return {"data": None}

    except Exception as e:
        print(f"获取股票信息失败: {e}")
        return {"data": None}


@app.get("/api/stock/flow")
def get_money_flow(secid: str = Query(..., description="证券ID")):
    """获取资金流向（模拟数据，保持兼容性）"""
    try:
        return {
            "data": {
                "klines": []
            }
        }
    except Exception as e:
        return {"data": None}


@app.get("/api/stock/quote")
def get_stock_quote(secids: str = Query(..., description="证券ID列表，逗号分隔，如 1.600519,0.000858")):
    """批量获取实时报价（腾讯接口，极快）"""
    import urllib.request
    try:
        id_list = [s.strip() for s in secids.split(",") if s.strip()]
        # secid (1.600519) -> 腾讯格式 (sh600519)
        tencent_codes = []
        for sid in id_list:
            parts = sid.split(".")
            if len(parts) == 2:
                code = parts[1]
                prefix = "sh" if parts[0] == "1" else "sz"
                tencent_codes.append(f"{prefix}{code}")
            else:
                tencent_codes.append(sid)

        url = f"https://qt.gtimg.cn/q={','.join(tencent_codes)}"
        handler = urllib.request.ProxyHandler({})
        opener = urllib.request.build_opener(handler)
        resp = opener.open(url, timeout=5)
        data = resp.read().decode("gbk")

        results = {}
        for line in data.strip().split(";"):
            line = line.strip()
            if not line:
                continue
            parts = line.split("~")
            if len(parts) > 45:
                raw_key = line.split("=")[0] if "=" in line else ""
                code = parts[2] if len(parts) > 2 else ""
                mkt = "1" if raw_key.endswith(f"sh{code}") or code.startswith("6") else "0"
                secid = f"{mkt}.{code}"
                try:
                    results[secid] = {
                        "name": parts[1],
                        "close": float(parts[3]) if parts[3] else 0,
                        "chgPct": float(parts[32]) if parts[32] else 0,
                    }
                except (ValueError, IndexError):
                    pass
        return {"data": results}
    except Exception as e:
        print(f"批量报价失败: {e}")
        return {"data": {}}


@app.get("/api/train/pool")
def get_train_pool():
    """
    获取随机训练股票池
    使用沪深300 + 中证500成分股（共~800只大市值A股）
    结果缓存24小时
    """
    global _train_pool_cache, _train_pool_cache_time

    # 24小时缓存
    if (_train_pool_cache is not None and
        _train_pool_cache_time is not None and
        (datetime.now() - _train_pool_cache_time).total_seconds() < 86400):
        return {"data": _train_pool_cache, "cached": True}

    try:
        pool = []
        seen_codes = set()

        # 获取沪深300 + 中证500成分股
        for index_code in ['000300', '000905']:
            index_label = 'hs300' if index_code == '000300' else 'csi500'
            try:
                df = ak.index_stock_cons_csindex(symbol=index_code)
                if df is not None and not df.empty:
                    # 列: 日期, 指数代码, 指数名称, 指数英文名称, 成分券代码, 成分券名称, 成分券英文名称, 交易所, 交易所英文名称
                    code_col = df.columns[4]  # 成分券代码
                    name_col = df.columns[5]  # 成分券名称
                    exchange_col = df.columns[7]  # 交易所

                    for _, row in df.iterrows():
                        code = str(row[code_col]).strip()
                        name = str(row[name_col]).strip()
                        exchange = str(row[exchange_col]).strip()

                        if code in seen_codes:
                            continue
                        # 排除ST
                        if 'ST' in name.upper():
                            continue

                        seen_codes.add(code)
                        # 判断市场: 6开头=沪市(1), 其他=深市(0)
                        mkt = "1" if code.startswith("6") else "0"
                        pool.append({
                            "code": code,
                            "name": name,
                            "mkt": mkt,
                            "secid": f"{mkt}.{code}",
                            "index": index_label,
                        })
                    print(f"指数 {index_code} 获取成功: {len(df)}只")
            except Exception as e:
                print(f"获取指数 {index_code} 成分股失败: {e}")

        if pool:
            _train_pool_cache = pool
            _train_pool_cache_time = datetime.now()
            print(f"训练股票池加载完成: {len(pool)}只")
        else:
            print("警告: 训练股票池为空")

        return {"data": pool, "cached": False}

    except Exception as e:
        print(f"获取训练股票池失败: {e}")
        return {"data": [], "error": str(e)}


@app.get("/api/stock/cap")
def get_stock_cap(code: str = Query(..., description="股票代码，如600519")):
    """获取股票总市值（腾讯接口）"""
    import urllib.request
    try:
        prefix = "sh" if code.startswith("6") else "sz"
        url = f"https://qt.gtimg.cn/q={prefix}{code}"
        req = urllib.request.Request(url)
        resp = urllib.request.urlopen(req, timeout=5)
        data = resp.read().decode("gbk")
        parts = data.split("~")
        if len(parts) > 45 and parts[45]:
            cap_yi = float(parts[45])
            return {"data": {"总市值": cap_yi * 100000000}}
        return {"data": None}
    except Exception as e:
        print(f"获取市值失败 {code}: {e}")
        return {"data": None, "error": str(e)}


@app.get("/api/stock/profile")
def get_stock_profile(code: str = Query(..., description="股票代码")):
    """获取公司基本信息（东方财富）"""
    import urllib.request
    import json as _json
    import gzip
    try:
        prefix = "SH" if code.startswith("6") else "SZ"
        url = f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/CompanySurveyAjax?code={prefix}{code}"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://emweb.securities.eastmoney.com",
            "Accept-Encoding": "gzip",
        })
        resp = urllib.request.urlopen(req, timeout=4)
        raw = resp.read()
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        data = _json.loads(raw)
        if "jbzl" in data:
            j = data["jbzl"]
            f = data.get("fxxg", {})
            result = {
                "name": j.get("gsmc", ""),
                "eng_name": j.get("ywmc", ""),
                "industry": j.get("sshy", ""),
                "industry_detail": j.get("sszjhhy", ""),
                "exchange": j.get("ssjys", ""),
                "stock_type": j.get("zqlb", ""),
                "region": j.get("qy", ""),
                "chairman": j.get("frdb", ""),
                "gm": j.get("zjl", ""),
                "secretary": j.get("dm", ""),
                "employees": j.get("gyrs", ""),
                "reg_capital": j.get("zczb", ""),
                "website": j.get("gswz", ""),
                "address": j.get("bgdz", ""),
                "intro": j.get("gsjj", ""),
                "business": j.get("jyfw", ""),
                "list_date": f.get("ssrq", ""),
                "ipo_price": f.get("mgfxj", ""),
            }
            # 获取板块/概念
            try:
                board_url = f"https://datacenter.eastmoney.com/securities/api/data/get?type=RPT_F10_CORETHEME_BOARDTYPE&sty=BOARD_NAME,BOARD_CODE,BOARD_TYPE&filter=(SECURITY_CODE=%22{code}%22)&p=1&ps=50&sr=1&st=BOARD_CODE&token=894050c76af8597a853f5b408b759f5d"
                breq = urllib.request.Request(board_url, headers={"User-Agent": "Mozilla/5.0"})
                bresp = urllib.request.urlopen(breq, timeout=4)
                bdata = _json.loads(bresp.read())
                boards = bdata.get("result", {}).get("data", [])
                skip = {"HS300_", "央视50_", "上证50_", "上证180_", "MSCI中国", "富时罗素", "标准普尔", "融资融券", "沪股通", "深股通", "证金持股", "茅指数"}
                result["concepts"] = [b["BOARD_NAME"] for b in boards if not b.get("BOARD_TYPE") and b["BOARD_NAME"] not in skip and not b["BOARD_NAME"].endswith("_")]
                result["sectors"] = [b["BOARD_NAME"] for b in boards if b.get("BOARD_TYPE")]
            except Exception as e2:
                print(f"获取板块失败: {e2}")
                result["concepts"] = []
                result["sectors"] = []
            return {"data": result}
        return {"data": None}
    except Exception as e:
        print(f"获取公司信息失败 {code}: {e}")
        return {"data": None}


INDUSTRY_CHAIN = {
    "酿酒行业": {"up": ["高粱", "小麦", "水源", "酒曲", "包装材料", "玻璃瓶", "纸箱"], "mid": ["酿造", "勾调", "储存陈化", "灌装"], "down": ["白酒零售", "餐饮渠道", "商超", "电商", "礼品市场", "团购"]},
    "银行": {"up": ["央行货币政策", "同业拆借", "居民存款", "企业存款"], "mid": ["信贷业务", "理财产品", "支付结算", "信用卡"], "down": ["个人贷款", "企业贷款", "房贷", "消费金融"]},
    "证券": {"up": ["交易所", "监管政策", "资金来源"], "mid": ["经纪业务", "投行业务", "资管业务", "自营业务"], "down": ["散户投资者", "机构投资者", "上市企业"]},
    "保险": {"up": ["再保险", "资金池", "精算模型"], "mid": ["寿险", "财险", "健康险", "投资管理"], "down": ["个人客户", "企业客户", "银保渠道"]},
    "房地产": {"up": ["土地出让", "建材", "钢铁", "水泥", "设计院"], "mid": ["住宅开发", "商业地产", "物业管理"], "down": ["购房者", "租赁市场", "商业客户"]},
    "汽车": {"up": ["钢铁", "铝材", "芯片", "轮胎", "玻璃", "电池"], "mid": ["整车制造", "总装", "质检"], "down": ["4S店", "汽车经销", "出口", "网约车"]},
    "电力设备": {"up": ["铜材", "硅钢片", "绝缘材料", "稀土"], "mid": ["变压器", "开关设备", "电缆", "配电设备"], "down": ["电网公司", "新能源电站", "工业用户"]},
    "光伏": {"up": ["多晶硅", "银浆", "EVA胶膜", "玻璃"], "mid": ["硅片", "电池片", "组件", "逆变器"], "down": ["地面电站", "分布式光伏", "工商业屋顶"]},
    "电池": {"up": ["碳酸锂", "钴", "镍", "石墨", "电解液", "隔膜"], "mid": ["电芯制造", "PACK组装", "BMS"], "down": ["新能源车企", "储能电站", "两轮电动车"]},
    "半导体": {"up": ["硅片", "光刻胶", "特种气体", "靶材"], "mid": ["芯片设计", "晶圆制造", "封装测试"], "down": ["消费电子", "汽车电子", "通信设备", "工业控制"]},
    "消费电子": {"up": ["芯片", "面板", "电池", "结构件", "摄像头模组"], "mid": ["整机组装", "软件开发", "品牌运营"], "down": ["线上渠道", "线下门店", "运营商", "企业采购"]},
    "医药": {"up": ["原料药", "中药材", "辅料", "包装材料"], "mid": ["药品研发", "生产制造", "质量控制"], "down": ["医院", "药店", "线上药房", "基层医疗"]},
    "医疗器械": {"up": ["电子元器件", "塑料", "金属材料", "传感器"], "mid": ["设备制造", "体外诊断", "高值耗材"], "down": ["医院", "体检中心", "第三方检验"]},
    "食品饮料": {"up": ["农产品", "糖", "奶源", "包装材料"], "mid": ["食品加工", "饮料生产", "品牌营销"], "down": ["商超", "便利店", "电商", "餐饮"]},
    "家用电器": {"up": ["压缩机", "面板", "芯片", "钢板", "铜管"], "mid": ["产品设计", "生产制造", "品控"], "down": ["线下卖场", "电商平台", "工程渠道", "出口"]},
    "软件": {"up": ["云服务器", "开源框架", "数据库"], "mid": ["产品研发", "实施交付", "运维服务"], "down": ["政府", "金融", "制造业", "互联网企业"]},
    "计算机": {"up": ["芯片", "PCB", "存储器", "电源"], "mid": ["整机制造", "系统集成", "解决方案"], "down": ["政企客户", "教育", "医疗", "金融"]},
    "通信": {"up": ["芯片", "PCB", "光模块", "天线"], "mid": ["基站设备", "核心网", "传输设备"], "down": ["运营商", "企业专网", "数据中心"]},
    "互联网": {"up": ["云计算", "CDN", "服务器", "带宽"], "mid": ["平台运营", "内容生产", "广告系统"], "down": ["C端用户", "广告主", "商家"]},
    "钢铁": {"up": ["铁矿石", "焦炭", "废钢", "合金"], "mid": ["炼铁", "炼钢", "轧钢"], "down": ["建筑", "汽车", "机械", "家电", "造船"]},
    "化工": {"up": ["石油", "天然气", "煤炭", "矿产"], "mid": ["基础化工", "精细化工", "新材料"], "down": ["农业", "纺织", "建材", "电子"]},
    "军工": {"up": ["特种钢材", "复合材料", "电子元器件"], "mid": ["航空装备", "航天装备", "兵器装备", "船舶"], "down": ["国防建设", "军贸出口", "民用航空"]},
    "农林牧渔": {"up": ["种子", "饲料", "化肥", "农药", "农机"], "mid": ["种植", "养殖", "水产"], "down": ["食品加工", "批发市场", "商超", "出口"]},
    "旅游": {"up": ["交通基建", "地产物业", "餐饮供应链"], "mid": ["酒店运营", "景区运营", "旅行社"], "down": ["休闲旅客", "商务差旅", "会议会展"]},
    "传媒": {"up": ["IP版权", "内容创作", "技术平台"], "mid": ["影视制作", "游戏开发", "广告营销", "出版"], "down": ["院线", "流媒体", "广告主", "读者"]},
    "建筑": {"up": ["钢铁", "水泥", "玻璃", "工程机械"], "mid": ["设计", "施工", "装修"], "down": ["房地产", "基建", "工业厂房"]},
    "纺织服装": {"up": ["棉花", "化纤", "面料", "辅料"], "mid": ["纺纱", "织造", "印染", "成衣"], "down": ["品牌零售", "电商", "出口"]},
    "有色金属": {"up": ["矿石开采", "冶炼辅料", "能源"], "mid": ["冶炼", "精炼", "加工"], "down": ["电子", "新能源", "建筑", "航空航天"]},
    "煤炭": {"up": ["采矿设备", "爆破材料", "运输"], "mid": ["露天开采", "井下开采", "洗选加工"], "down": ["火电", "钢铁", "化工", "建材"]},
    "电力": {"up": ["煤炭", "天然气", "风机", "光伏组件"], "mid": ["火力发电", "风力发电", "水力发电", "核电"], "down": ["电网", "工商业用户", "居民用户"]},
    "环保": {"up": ["设备制造", "膜材料", "催化剂"], "mid": ["污水处理", "固废处理", "大气治理", "环境监测"], "down": ["政府项目", "工业企业", "市政设施"]},
    "物流": {"up": ["运输车辆", "仓储设施", "信息系统"], "mid": ["干线运输", "仓储管理", "配送", "供应链服务"], "down": ["电商", "制造业", "零售", "生鲜"]},
}


@app.get("/api/stock/chain")
def get_stock_chain(code: str = Query(..., description="股票代码")):
    """获取产业链数据（行业模板+主营构成）"""
    import urllib.request
    import gzip
    import json as _json

    def _fetch_json(url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://emweb.securities.eastmoney.com", "Accept-Encoding": "gzip"})
        resp = urllib.request.urlopen(req, timeout=5)
        raw = resp.read()
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        return _json.loads(raw)

    try:
        prefix = "SH" if code.startswith("6") else "SZ"
        info = _fetch_json(f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/CompanySurveyAjax?code={prefix}{code}")
        industry = info.get("jbzl", {}).get("sshy", "")
        company = info.get("jbzl", {}).get("agjc", "")

        # 主营构成
        biz_products = []
        try:
            biz = _fetch_json(f"https://emweb.securities.eastmoney.com/PC_HSF10/BusinessAnalysis/PageAjax?code={prefix}{code}")
            seen = set()
            for item in biz.get("zygcfx", []):
                if item.get("MAINOP_TYPE") == "2" and item.get("REPORT_DATE", "").startswith("202"):
                    ratio = item.get("MBI_RATIO", 0)
                    name = item.get("ITEM_NAME", "")
                    if ratio and ratio > 0.01 and name not in seen:
                        seen.add(name)
                        biz_products.append({"name": name, "ratio": round(ratio * 100, 1)})
        except Exception:
            pass

        # 匹配产业链模板
        chain = None
        for key in INDUSTRY_CHAIN:
            if key in industry or industry in key:
                chain = INDUSTRY_CHAIN[key]
                break

        return {"data": {
            "company": company,
            "industry": industry,
            "biz_products": biz_products[:6],
            "chain": chain,
        }}
    except Exception as e:
        print(f"产业链数据获取失败 {code}: {e}")
        return {"data": None}


# ===== 历史估值（PE / PB）=====
# 数据源：
#   1) 东方财富估值分析（stock_value_em）：2018-01 起，按交易日，含 PE(TTM)/PE(静)/PB/PS/总市值
#   2) 百度股市通（stock_zh_valuation_baidu）：更早年份，但只有 PE(TTM) 且为周/月频稀疏采样
# 两者按日期合并，同一天以东财为准；更早的日期用最近的前一个点近似。
_valuation_cache: Dict[str, Any] = {}
_VALUATION_TTL = 6 * 3600  # 缓存 6 小时


def _num(v, nd=2):
    """安全转 float，NaN/inf/非数 返回 None"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(f, nd)


def _fetch_valuation_em(code: str) -> List[Dict[str, Any]]:
    """东方财富个股估值历史（日频，2018-01 至今）"""
    df = ak.stock_value_em(symbol=code)
    items: List[Dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        d = str(r.get("数据日期"))[:10]
        if len(d) != 10:
            continue
        pe_ttm = _num(r.get("PE(TTM)"))
        pe_static = _num(r.get("PE(静)"))
        if pe_ttm is None and pe_static is None:
            continue
        items.append({
            "date": d,
            "pe_ttm": pe_ttm,
            "pe_static": pe_static,
            "pb": _num(r.get("市净率")),
            "ps": _num(r.get("市销率")),
            "total_mv": _num(r.get("总市值"), 0),
            "close": _num(r.get("当日收盘价")),
            "src": "eastmoney",
        })
    return items


def _fetch_valuation_baidu(code: str) -> List[Dict[str, Any]]:
    """百度股市通市盈率(TTM)历史（早期年份，稀疏采样）"""
    df = ak.stock_zh_valuation_baidu(symbol=code, indicator="市盈率(TTM)", period="全部")
    items: List[Dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        d = str(r.get("date"))[:10]
        v = _num(r.get("value"))
        if len(d) != 10 or v is None:
            continue
        items.append({"date": d, "pe_ttm": v, "src": "baidu"})
    return items


def _load_valuation(code: str) -> Dict[str, Any]:
    """合并两个数据源的估值序列，带内存缓存"""
    now = time.time()
    hit = _valuation_cache.get(code)
    if hit and now - hit["ts"] < _VALUATION_TTL:
        return hit

    merged: Dict[str, Dict[str, Any]] = {}
    sources: List[str] = []

    # 先放百度（覆盖更早年份），再放东财（同日覆盖，且含 PB 等字段）
    for fn, name in ((_fetch_valuation_baidu, "baidu"), (_fetch_valuation_em, "eastmoney")):
        try:
            rows = fn(code)
            if rows:
                for it in rows:
                    merged[it["date"]] = it
                sources.append(name)
        except Exception as e:
            print(f"估值数据源 {name} 失败 {code}: {e}")

    items = [merged[k] for k in sorted(merged.keys())]
    payload = {
        "code": code,
        "sources": sources,
        "items": items,
        "ts": now,
    }
    if len(_valuation_cache) > 300:
        _valuation_cache.clear()
    _valuation_cache[code] = payload
    return payload


def _valuation_lookup(items: List[Dict[str, Any]], date: str) -> Optional[Dict[str, Any]]:
    """取 date 当天或之前最近一个交易日的估值"""
    if not items:
        return None
    dates = [it["date"] for it in items]
    i = bisect.bisect_right(dates, date) - 1
    if i < 0:
        return None
    return items[i]


@app.get("/api/stock/valuation")
def get_stock_valuation(
    code: str = Query(..., description="股票代码，如 600519"),
    refresh: int = Query(0, description="1=强制刷新缓存"),
):
    """历史估值序列：PE(TTM)/PE(静)/PB/市销率/总市值，按日期升序

    - 2018-01 起为日频（东方财富）
    - 更早年份来自百度股市通，为稀疏采样（周/月频），可用作近似参考
    """
    code = code.strip()
    if refresh:
        _valuation_cache.pop(code, None)
    try:
        data = _load_valuation(code)
        items = data["items"]
        if not items:
            return {"data": None, "note": "该标的无估值数据（ETF/可转债或数据源不可用）"}
        return {
            "data": {
                "code": code,
                "sources": data["sources"],
                "count": len(items),
                "start": items[0]["date"],
                "end": items[-1]["date"],
                "items": items,
            }
        }
    except Exception as e:
        print(f"估值数据获取失败 {code}: {e}")
        return {"data": None, "error": str(e)}


@app.get("/api/stock/pe")
def get_stock_pe(
    code: str = Query(..., description="股票代码，如 600519"),
    date: str = Query(..., description="日期 YYYY-MM-DD，取当日或之前最近交易日"),
):
    """查询指定日期（或之前最近交易日）的估值：PE(TTM)/PE(静)/PB/总市值"""
    code = code.strip()
    try:
        data = _load_valuation(code)
        items = data["items"]
        row = _valuation_lookup(items, date)
        if not row:
            return {"data": None, "note": "该日期无估值数据"}
        # 计算该 PE 在自身历史中的分位
        pct = None
        if row.get("pe_ttm"):
            vals = sorted(x["pe_ttm"] for x in items if x.get("pe_ttm") and x["pe_ttm"] > 0)
            if len(vals) >= 60:
                pct = round(bisect.bisect_right(vals, row["pe_ttm"]) / len(vals) * 100, 1)
        return {"data": {**row, "query_date": date, "pe_percentile": pct}}
    except Exception as e:
        print(f"PE查询失败 {code} {date}: {e}")
        return {"data": None, "error": str(e)}


# ===== 所属板块 + 行业平均 PE =====
# 东财 slist 返回个股所属全部板块，顺序为：行业层级（一级→三级）→ 地域板块 → 概念板块。
# 行业 PE 由板块成分股的 PE(TTM) 现场统计：市值加权 + 中位数，比单一板块点位更可解释。
_industry_cache: Dict[str, Any] = {}
_board_cache: Dict[str, Any] = {}
_INDUSTRY_TTL = 1800  # 30 分钟

_EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://quote.eastmoney.com/",
}


def _em_json(url: str, tries: int = 3, timeout: int = 10):
    """请求东方财富 JSON 接口，带重试（东财偶发掐连接）"""
    import urllib.request
    import json as _json
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers=_EM_HEADERS)
            raw = urllib.request.urlopen(req, timeout=timeout).read()
            return _json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            last = e
            time.sleep(0.6)
    raise last


def _em_boards_of_stock(secid: str, tries: int = 2, timeout: int = 6) -> List[Dict[str, Any]]:
    """个股所属板块列表（行业层级在前）"""
    url = ("https://push2.eastmoney.com/api/qt/slist/get?spt=3&fltt=1&invt=2"
           f"&fields=f12,f13,f14,f3&secid={secid}&pn=1&pz=40")
    d = _em_json(url, tries=tries, timeout=timeout)
    diff = (d.get("data") or {}).get("diff") or {}
    rows = [diff[k] for k in sorted(diff.keys(), key=lambda x: int(x))]
    out = []
    for r in rows:
        code, name = r.get("f12"), r.get("f14")
        if not code or not name:
            continue
        out.append({"code": code, "name": name})
    return out


def _board_stats(bk: str, tries: int = 2, timeout: int = 8) -> Dict[str, Any]:
    """板块成分股 PE 统计（市值加权 PE + 中位数 + 算术平均），附带成分股 PE 表"""
    url = ("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=500&po=1&np=1"
           f"&fltt=2&invt=2&fid=f3&fs=b:{bk}&fields=f12,f14,f9,f20")
    d = _em_json(url, tries=tries, timeout=timeout)
    diff = (d.get("data") or {}).get("diff") or []
    stocks = []
    for r in diff:
        pe = _num(r.get("f9"))
        cap = _num(r.get("f20"), 0)
        stocks.append({"code": r.get("f12"), "name": r.get("f14"), "pe": pe, "cap": cap})
    vals = [s["pe"] for s in stocks if s["pe"] and s["pe"] > 0]
    cap_sum = sum(s["cap"] for s in stocks if s["pe"] and s["pe"] > 0 and s["cap"])
    ni_sum = sum(s["cap"] / s["pe"] for s in stocks if s["pe"] and s["pe"] > 0 and s["cap"])
    vals_sorted = sorted(vals)
    n = len(vals_sorted)
    return {
        "board": bk,
        "count": len(stocks),
        "pe_count": n,
        "pe_weighted": round(cap_sum / ni_sum, 2) if ni_sum else None,
        "pe_median": round(vals_sorted[n // 2], 2) if n else None,
        "pe_mean": round(sum(vals) / n, 2) if n else None,
        "stocks": stocks,
    }


def _s(v) -> str:
    """安全转字符串（NaN/None -> ''）"""
    if v is None:
        return ""
    try:
        if v != v:  # NaN
            return ""
    except Exception:
        pass
    return str(v).strip()


# ----- 巨潮（证监会/上市协会行业分类）静态市盈率表，全行业一次拉取 -----
_cninfo_pe_cache: Dict[str, Any] = {"rows": None, "date": None, "ts": 0}


def _cninfo_industry_pe() -> Dict[str, Any]:
    """{行业名称: {pe_weighted, pe_median, pe_mean, count, date}}，按日缓存 6 小时"""
    now = time.time()
    if _cninfo_pe_cache["rows"] and now - _cninfo_pe_cache["ts"] < 6 * 3600:
        return _cninfo_pe_cache["rows"]
    from datetime import timedelta
    rows: Dict[str, Any] = {}
    used = None
    for i in range(7):
        day = (datetime.now() - timedelta(days=i)).strftime("%Y%m%d")
        try:
            df = ak.stock_industry_pe_ratio_cninfo(symbol="证监会行业分类", date=day)
        except Exception as e:
            print(f"巨潮行业PE {day} 失败: {e}")
            continue
        if df is None or df.empty:
            continue
        for _, r in df.iterrows():
            name = _s(r.get("行业名称"))
            if not name:
                continue
            rows[name] = {
                "date": _s(r.get("变动日期"))[:10],
                "count": _num(r.get("纳入计算公司数量"), 0),
                "pe_weighted": _num(r.get("静态市盈率-加权平均")),
                "pe_median": _num(r.get("静态市盈率-中位数")),
                "pe_mean": _num(r.get("静态市盈率-算术平均")),
            }
        used = day
        break
    if rows:
        _cninfo_pe_cache.update({"rows": rows, "date": used, "ts": now})
    return rows


def _cninfo_stock_industry(code: str) -> Optional[str]:
    """巨潮公司概况中的「所属行业」（证监会/上市协会分类，如 酒、饮料和精制茶制造业）"""
    df = ak.stock_profile_cninfo(symbol=code)
    if df is None or df.empty:
        return None
    name = _s(df.iloc[0].get("所属行业"))
    return name or None


@app.get("/api/stock/industry")
def get_stock_industry(
    code: str = Query(..., description="股票代码，如 600519"),
    secid: Optional[str] = Query(None, description="可选，如 1.600519"),
    refresh: int = Query(0, description="1=强制刷新缓存"),
):
    """个股所属板块 + 行业平均 PE

    - 行业归属：巨潮（证监会/上市协会分类）为主，东财行业板块链条（食品饮料→白酒Ⅲ）为增强
    - 行业平均 PE：优先东财成分股市值加权（TTM 口径），失败时用巨潮静态市盈率（加权/中位数）
    """
    code = code.strip()
    if refresh:
        _industry_cache.pop(code, None)
    hit = _industry_cache.get(code)
    if hit and time.time() - hit["ts"] < _INDUSTRY_TTL:
        return {"data": hit["data"]}

    if not secid:
        secid = ("1." if code.startswith(("6", "5", "9")) else "0.") + code

    data: Dict[str, Any] = {
        "code": code,
        "boards": [],
        "board_name": None,
        "industry": None,
        "board_pe": None,
        "board_pe_median": None,
        "board_count": None,
        "industry_pe": None,
        "industry_pe_median": None,
        "industry_count": None,
        "industry_pe_date": None,
        "pe_basis": None,
        "stock_pe": None,
        "source": [],
    }

    # 1) 巨潮行业归属 + 行业静态 PE（稳定，不依赖东财行情接口）
    try:
        ind = _cninfo_stock_industry(code)
        if ind:
            data["industry"] = ind
            data["source"].append("cninfo")
            row = _cninfo_industry_pe().get(ind)
            if row:
                data["industry_pe"] = row["pe_weighted"]
                data["industry_pe_median"] = row["pe_median"]
                data["industry_count"] = row["count"]
                data["industry_pe_date"] = row["date"]
    except Exception as e:
        print(f"巨潮行业获取失败 {code}: {e}")

    # 2) 东财行业板块链 + 成分股加权 PE（可能被限流，失败不影响整体）
    try:
        boards = _em_boards_of_stock(secid, tries=1, timeout=5)
        chain = []
        for b in boards:
            if b["name"].endswith("板块"):  # 地域板块，行业链到此结束
                break
            chain.append(b)
            if len(chain) >= 3:
                break
        data["boards"] = chain
        if chain:
            # 东财返回顺序不固定：优先 Ⅲ 级、其次 Ⅱ 级；同类里取名字更长的（通常更具体）
            main = max(chain, key=lambda b: _board_level(b["name"]) * 100 + len(b["name"]))
            chain.sort(key=lambda b: _board_level(b["name"]))
            data["boards"] = chain
            data["board_name"] = main["name"]
            stats = _board_stats(chain[-1]["code"], tries=1, timeout=6)
            if stats.get("pe_weighted") or stats.get("pe_median"):
                data["board_pe"] = stats["pe_weighted"]
                data["board_pe_median"] = stats["pe_median"]
                data["board_count"] = stats["count"]
                data["source"].append("eastmoney")
                mine = next((s for s in stats["stocks"] if s["code"] == code), None)
                if mine and mine.get("pe"):
                    data["stock_pe"] = mine["pe"]
    except Exception as e:
        print(f"东财行业板块获取失败 {code}: {e}")

    if not data["industry"] and not data["boards"]:
        return {"data": None, "note": "未获取到行业信息（数据源超时）"}

    if data["board_pe"]:
        data["pe_basis"] = "TTM"
    elif data["industry_pe"]:
        data["pe_basis"] = "静态"
    _industry_cache[code] = {"ts": time.time(), "data": data}
    return {"data": data}


def _board_level(name: str) -> int:
    """行业板块层级：Ⅰ < Ⅱ < Ⅲ（东财返回顺序不固定，按名称后缀判断更稳）"""
    if name.endswith(("Ⅲ", "III")):
        return 3
    if name.endswith(("Ⅱ", "II")):
        return 2
    if name.endswith(("Ⅰ", "I")):
        return 1
    return 0


def _to_ashare_code(secid: str) -> str:
    """将 secid (1.600519) 转为 Ashare 格式 (sh600519)"""
    if "." in secid:
        mkt, code = secid.split(".", 1)
    else:
        code = secid
        mkt = "1" if code.startswith("6") else "0"
    return ("sh" if mkt == "1" else "sz") + code


@app.get("/api/quote")
def get_quote(secid: str = Query(..., description="证券ID")):
    """获取实时报价（最新1根日线）"""
    try:
        acode = _to_ashare_code(secid)
        df = ashare_get_price(acode, frequency='1d', count=1)
        if df is not None and not df.empty:
            row = df.iloc[-1]
            return {"data": {
                "close": float(row["close"]),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "volume": float(row["volume"]),
            }}
        return {"data": None}
    except Exception as e:
        print(f"实时报价失败: {e}")
        return {"data": None}


@app.get("/api/realtime/kline")
def get_realtime_kline(
    secid: str = Query(..., description="证券ID，格式: 1.600519"),
    frequency: str = Query("15m", description="周期: 1m,5m,15m,30m,60m"),
    count: int = Query(48, description="获取根数")
):
    """获取实时分钟K线（盘中）"""
    try:
        acode = _to_ashare_code(secid)
        df = ashare_get_price(acode, frequency=frequency, count=count)
        if df is None or df.empty:
            return {"data": None}
        klines = []
        prev_close = None
        for idx, row in df.iterrows():
            time_str = idx.strftime("%Y-%m-%d %H:%M")
            o, c, h, l, v = float(row["open"]), float(row["close"]), float(row["high"]), float(row["low"]), float(row["volume"])
            chg_pct = ((c - prev_close) / prev_close * 100) if prev_close else 0
            chg_amt = (c - prev_close) if prev_close else 0
            amp = ((h - l) / prev_close * 100) if prev_close else 0
            klines.append(f"{time_str},{o:.2f},{c:.2f},{h:.2f},{l:.2f},{int(v)},0,{amp:.2f},{chg_pct:.2f},{chg_amt:.4f},0")
            prev_close = c
        return {"data": {"klines": klines, "code": secid}}
    except Exception as e:
        print(f"实时分钟线失败: {e}")
        return {"data": None}


@app.get("/api/etf/holdings")
def get_etf_holdings(code: str = Query(..., description="ETF代码")):
    """获取ETF持仓占比"""
    import urllib.request
    import gzip
    import re
    try:
        url = f"https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jjcc&code={code}&topline=20&year=&month=&rt=0.123"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com"})
        resp = urllib.request.urlopen(req, timeout=8)
        raw = resp.read()
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        html = raw.decode("utf-8")
        rows = re.findall(
            r"<td>(\d+)</td><td><a[^>]*>(\d{6})</a></td><td[^>]*><a[^>]*>(.*?)</a></td>.*?<td class=['\"]tor['\"]>([\d.]+)%</td>",
            html, re.S
        )
        holdings = []
        for rank, stock_code, name, ratio in rows[:15]:
            holdings.append({"rank": int(rank), "code": stock_code, "name": name, "ratio": float(ratio)})
        return {"data": holdings}
    except Exception as e:
        print(f"获取ETF持仓失败 {code}: {e}")
        return {"data": []}


@app.on_event("startup")
async def preload_train_pool():
    """启动时后台预加载股票池 + 搜索用的全市场列表（避免首次搜索卡十几秒）"""
    import asyncio
    _kick_refresh()  # 线程里跑，不占事件循环

    async def _load():
        try:
            await get_train_pool()
            print("✓ 股票池预加载完成")
        except Exception as e:
            print(f"✗ 股票池预加载失败: {e}")
    asyncio.create_task(_load())


# 静态页面：让 http://127.0.0.1:8000/kline-replay.html 直接可访问，
# 这样只需要跑一个进程、一个端口，前端和接口同源，也不会再有跨域/开网页没反应的问题。
# 注意：必须放在所有 API 路由之后，否则会吃掉 /api/*
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PAGE_FILE = "kline-replay.html"
try:
    from fastapi.staticfiles import StaticFiles
    if os.path.exists(os.path.join(BASE_DIR, PAGE_FILE)):
        app.mount("/", StaticFiles(directory=BASE_DIR, html=False), name="static")
except Exception as _e:
    print(f"静态页面挂载失败: {_e}")


if __name__ == "__main__":
    print("=" * 50)
    print("K线回放 · 数据服务")
    print("=" * 50)
    print(f"页面:    http://127.0.0.1:8000/{PAGE_FILE}")
    print("API文档: http://127.0.0.1:8000/docs")
    print("=" * 50)
    uvicorn.run(app, host="0.0.0.0", port=8000)
