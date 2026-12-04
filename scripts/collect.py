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

# ---- 과열도 계산: 각 지표의 '최근 1년 내 위치(백분위)'를 평균 ----
def align(series, dates):
    ks = sorted(series); out = []
    for d in dates:
        i = bisect.bisect_right(ks, d) - 1
        out.append(series[ks[i]] if i >= 0 else None)
    return out

def pct(window, x): return sum(v <= x for v in window) / len(window) * 100

# 금융투자협회 API 값의 단위: 백만원으로 가정 -> 조원 표시(1조원 = 1,000,000백만원)
# 뉴스(예: 신용융자 약 28~33조, 예탁금 약 100조 안팎)와 맞는지 확인하고, 안 맞으면 이 숫자만 고치세요
UNIT = 1_000_000

def label(v):
    return "매우 냉각" if v < 20 else "냉각" if v < 40 else "중립" if v < 60 else "과열 조짐" if v < 80 else "과열"

def stat(n, c, al, last, fmt, win):
    w = [x for x in al[max(0, last - win + 1):last + 1] if x is not None]
    cur, avg = al[last], sum(w) / len(w)
    return {"name": n, "pct": round(c[last], 0) if c[last] is not None else None,
            "cur": fmt(cur), "avg": fmt(avg), "dev": round((cur / avg - 1) * 100, 1) if avg else None}

def heat(parts, win=250, minn=120, show=90):
    # parts: {이름: (시계열dict, 반전여부, 표시용 원값 문자열 or None)}
    dates = sorted(next(iter(parts.values()))[0])
    comps = {}; als = {}
    for name, (s, inv, _) in parts.items():
        al = align(s, dates); als[name] = al; res = []
        for i, v in enumerate(al):
            w = [x for x in al[max(0, i - win + 1):i + 1] if x is not None]
            if v is None or len(w) < minn: res.append(None); continue
            p = pct(w, v); res.append(100 - p if inv else p)
        comps[name] = res
    total = []
    for i in range(len(dates)):
        v = [c[i] for c in comps.values() if c[i] is not None]
        total.append(sum(v) / len(v) if v else None)
    idx = [i for i, v in enumerate(total) if v is not None][-show:]
    if not idx: return None
    last = idx[-1]
    return {"asof": dates[last], "dates": [dates[i] for i in idx], "series": [round(total[i], 1) for i in idx],
            "latest": round(total[last], 1), "label": label(total[last]),
            "parts": [stat(n, c, als[n], last, parts[n][2], win) for n, c in comps.items()]}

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
    # 과열도
    parts = {}
    try:
        vix, hy = fred("VIXCLS"), fred("BAMLH0A0HYM2")
        parts["VIX(낮을수록 과열)"] = (vix, True, lambda v: f"{v:.1f}")
        parts["하이일드 스프레드(좁을수록 과열)"] = (hy, True, lambda v: f"{v:.2f}%p")
    except Exception as e: warn.append(f"FRED 심리지표 실패: {e}")
    if KEY:
        for name, title in (("deposit", "투자자예탁금"), ("credit", "신용융자 잔고")):
            try: parts[title] = (kofia(name), False, lambda v: f"{v / UNIT:.1f}조원")
            except Exception as e: warn.append(f"{title} 실패: {e}")
    else: warn.append("DATA_GO_KR_KEY 없음: 한국 지표 제외")
    if parts:
        h = heat(parts)
        if h: data["heat"] = h
    data["meta"] = {"updated": max(krw), "warnings": warn}
    pathlib.Path("data").mkdir(exist_ok=True)
    pathlib.Path("data/data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print("saved", data["meta"], data.get("heat", {}).get("latest"))

if __name__ == "__main__":
    main()
