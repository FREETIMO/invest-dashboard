import csv, io, json, os, bisect, datetime, urllib.request, urllib.parse, pathlib

def get(url):
    return urllib.request.urlopen(url, timeout=30).read().decode()

def fred(sid):
    out = {}
    for row in list(csv.reader(io.StringIO(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"))))[1:]:
        try: out[row[0]] = float(row[1])
        except (ValueError, IndexError): pass
    return out

def tail(d, n): return [d[k] for k in sorted(d)[-n:]]

# ---- 한국 금융투자협회 통계 (공공데이터포털, 무료 키 필요) ----
KEY = os.environ.get("DATA_GO_KR_KEY", "")
BASE = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService/"
# (오퍼레이션 이름, 값 필드) - 오류가 나면 포털 '상세기능'에서 이름을 확인해 여기만 고치세요
KOFIA = {
    "deposit": ("getSecuritiesMarketTotalCapitalInfo", "invrDpsgAmt"),  # 투자자예탁금
    "credit":  ("getGrantingOfCreditBalanceInfo", "crdTrFingWhl"),      # 신용거래융자
}

def kofia(name, days=520):
    op, field = KOFIA[name]
    start = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%Y%m%d")
    q = urllib.parse.urlencode({"serviceKey": urllib.parse.unquote(KEY), "resultType": "json",
                                "numOfRows": 1000, "pageNo": 1, "beginBasDt": start})
    items = json.loads(get(BASE + op + "?" + q))["response"]["body"]["items"]["item"]
    if isinstance(items, dict): items = [items]
    out = {}
    for it in items:
        d = it["basDt"]
        out[f"{d[:4]}-{d[4:6]}-{d[6:]}"] = float(str(it[field]).replace(",", ""))
    return out

# ---- 시장 열기 지표: 점수화 없이 실제 수치와 최근 1년 평균을 그대로 제공 ----
UNIT = 1_000_000  # 금융투자협회 값의 단위를 백만원으로 가정(조원 = 값/1,000,000). 뉴스 수치와 안 맞으면 이 숫자만 수정

def indicator(name, series, div, unit, nd, hint, win=250):
    ks = sorted(series)[-win:]
    vals = [series[k] / div for k in ks]
    cur, avg = vals[-1], sum(vals) / len(vals)
    return {"name": name, "unit": unit, "nd": nd, "hint": hint, "asof": ks[-1],
            "cur": round(cur, 3), "avg": round(avg, 3), "dev": round((cur / avg - 1) * 100, 1) if avg else None,
            "min": round(min(vals), 3), "max": round(max(vals), 3), "n": len(vals),
            "series": [round(v, 3) for v in vals]}

def main():
    warn = []
    # 환율 (Frankfurter, 일별)
    today = datetime.date.today(); start = today - datetime.timedelta(days=90)
    fx = json.loads(get(f"https://api.frankfurter.dev/v1/{start}..{today}?base=USD&symbols=KRW,JPY"))["rates"]
    krw = {d: r["KRW"] for d, r in fx.items()}; jpy = {d: r["JPY"] for d, r in fx.items()}
    cross = {d: krw[d] / jpy[d] * 100 for d in krw}
    # 금리
    y10, y3, m3 = fred("DGS10"), fred("DGS3"), fred("DTB3")
    data = {
        "fx": [["원/달러", round(tail(krw, 1)[0], 2), tail(krw, 40)],
               ["엔/달러", round(tail(jpy, 1)[0], 2), tail(jpy, 40)],
               ["엔/원(100엔)", round(tail(cross, 1)[0], 2), tail(cross, 40)]],
        "y10": tail({k: v for k, v in y10.items() if k in y3}, 60),
        "y3": tail({k: v for k, v in y3.items() if k in y10}, 60),
        "m3": tail(m3, 1)[0],
    }
    # 시장 열기 지표
    mk = []
    try:
        mk.append(indicator("VIX (공포지수)", fred("VIXCLS"), 1, "", 1, "S&P500 옵션이 예상하는 변동성. 낮을수록 시장이 안심, 높을수록 불안"))
        mk.append(indicator("하이일드 스프레드", fred("BAMLH0A0HYM2"), 1, "%p", 2, "위험한 회사채와 국채의 금리 차. 좁을수록 위험을 선호, 넓을수록 회피"))
    except Exception as e: warn.append(f"FRED 시장지표 실패: {e}")
    if KEY:
        for name, title, hint in (("deposit", "투자자예탁금", "증시 대기 자금. 많을수록 주식을 살 수 있는 현금이 많다는 뜻"),
                                  ("credit", "신용융자 잔고", "빚내서 주식을 산 금액. 많을수록 빚투가 많다는 뜻")):
            try: mk.insert(0 if name == "deposit" else 1, indicator(title, kofia(name), UNIT, "조원", 1, hint))
            except Exception as e: warn.append(f"{title} 실패: {e}")
    else: warn.append("DATA_GO_KR_KEY 없음: 한국 지표 제외")
    if mk: data["market"] = mk
    data["meta"] = {"updated": max(krw), "warnings": warn}
    pathlib.Path("data").mkdir(exist_ok=True)
    pathlib.Path("data/data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print("saved", data["meta"], [m["name"] for m in data.get("market", [])])

if __name__ == "__main__":
    main()
