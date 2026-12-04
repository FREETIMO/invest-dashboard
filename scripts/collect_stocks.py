"""관심종목 자동 데이터 수집 (1단계: 가격·차트·목표주가·실적)
- 입력 : watchlist.json (저장소 루트)
- 출력 : data/stocks.json
- 종목/항목별로 실패를 격리합니다. 한 종목의 가격 수집이 통째로 실패하면 이전 값을 유지합니다.
"""
import json, math, os, time, datetime, pathlib, re, html, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

KST = datetime.timezone(datetime.timedelta(hours=9))


def num(x, nd=None):
    try:
        if x is None:
            return None
        f = float(x)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, nd) if nd is not None else f
    except (TypeError, ValueError):
        return None


def day(ts):
    try:
        return ts.strftime("%Y-%m-%d")
    except Exception:
        return str(ts)[:10]


def retry(fn, what, warn, tries=3):
    last = ""
    for a in range(tries):
        try:
            return fn()
        except Exception as e:
            last = f"{type(e).__name__} {str(e)[:80]}"
            time.sleep(4 * (a + 1))        # 야후 요청 제한(429) 대비
    warn.append(f"{what} 실패: {last}")
    return None


# ---------- 항목별 수집 ----------
def get_price(t):
    h = t.history(period="5y", auto_adjust=False).dropna(subset=["Close"])
    if len(h) < 5:
        raise ValueError(f"가격 데이터 부족({len(h)})")
    vol = [int(x) for x in h["Volume"].fillna(0)]
    return {
        "px": {"d": [day(i) for i in h.index], "v": [round(float(x), 2) for x in h["Close"]]},
        "vol": vol[-1],
        "avgvol": int(sum(vol[-20:]) / len(vol[-20:])),
        "asof": day(h.index[-1]),
    }


def get_info(t):
    i = t.info or {}
    sp = num(i.get("shortPercentOfFloat"))
    return {
        "name": i.get("longName") or i.get("shortName"),
        "cur": i.get("currency"),
        "mcap": num(i.get("marketCap")),
        "pe": num(i.get("trailingPE"), 2),
        "fpe": num(i.get("forwardPE"), 2),
        "short": round(sp * 100, 1) if sp is not None else None,   # 유통주식 대비 공매도 비율(%)
        "beta": num(i.get("beta"), 2),
        "dtc": num(i.get("shortRatio"), 1),                         # 공매도 상환일수(거래량 대비)
        "sh_short": num(i.get("sharesShort")),                      # 공매도 잔고(주)
        "sh_short_prior": num(i.get("sharesShortPriorMonth")),      # 전월 공매도 잔고
        "sector": i.get("sector"),
        "industry": i.get("industry"),
    }


def get_earn(t):
    q = t.quarterly_income_stmt
    if q is None or q.empty:
        return []

    def row(*names):
        for n in names:
            if n in q.index:
                return q.loc[n]
        return None

    rev = row("Total Revenue", "Operating Revenue")
    ni = row("Net Income", "Net Income Common Stockholders")
    eps = row("Diluted EPS", "Basic EPS")
    out = []
    for col in sorted(q.columns)[-8:]:                  # 오래된 분기 -> 최신 분기
        out.append({
            "q": day(col),
            "rev": num(rev[col]) if rev is not None else None,
            "ni": num(ni[col]) if ni is not None else None,
            "eps": num(eps[col], 2) if eps is not None else None,
        })
    return out


def get_edates(t):
    df = t.get_earnings_dates(limit=8)
    out = []
    if df is None or df.empty:
        return out
    for idx, r in df.iterrows():
        out.append({
            "d": day(idx),
            "est": num(r.get("EPS Estimate"), 2),
            "act": num(r.get("Reported EPS"), 2),
            "sur": num(r.get("Surprise(%)"), 1),
        })
    return out


def get_next_earn(t, edates):
    today = datetime.date.today().isoformat()
    try:
        cal = t.calendar
        ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
        ds = sorted(str(x)[:10] for x in (ed or []) if str(x)[:10] >= today)
        if ds:
            return ds[0]
    except Exception:
        pass
    ds = sorted(e["d"] for e in (edates or []) if e["act"] is None and e["d"] >= today)
    return ds[0] if ds else None


def get_analyst(t):
    out = {}
    try:
        pt = t.analyst_price_targets
        if pt:
            out["pt"] = {k: num(pt.get(k), 2) for k in ("current", "low", "high", "mean", "median")}
    except Exception:
        pass
    try:
        rs = t.recommendations_summary
        if rs is not None and not rs.empty:
            r = rs.iloc[0]                               # 가장 최근(0m)
            out["rec"] = {k: int(r[k]) for k in ("strongBuy", "buy", "hold", "sell", "strongSell") if k in rs.columns}
    except Exception:
        pass
    try:
        ud = t.upgrades_downgrades
        rows = []
        if ud is not None and not ud.empty:
            for idx, r in ud.sort_index(ascending=False).head(8).iterrows():
                rows.append({
                    "d": day(idx),
                    "firm": str(r.get("Firm", "")),
                    "to": str(r.get("ToGrade", "")),
                    "from": str(r.get("FromGrade", "")),
                    "act": str(r.get("Action", "")),
                    "pt": num(r.get("currentPriceTarget"), 2),
                    "ppt": num(r.get("priorPriceTarget"), 2),
                })
        out["ud"] = rows
    except Exception:
        pass
    return out


# ---------- 뉴스 (구글 뉴스 RSS: 제목·링크·출처·날짜만 저장, 본문은 저장하지 않음) ----------
TAGS = [   # 제목 키워드로 하는 단순 자동 분류(참고용). 한 기사에 여러 개 붙을 수 있음
    ("계약", r"\b(contracts?|awards?|awarded|agreements?|partnerships?|selected|backlog|task order|nasa|space force|air force|department of defense|dod|pentagon|launch services)\b"),
    ("실적", r"\b(earnings|revenues?|results|guidance|quarterly|q[1-4]|fiscal|profit|loss(es)?)\b"),
    ("리스크", r"\b(delays?|delayed|postpone[sd]?|scrub(bed)?|anomaly|fail(s|ed|ure)?|lawsuits?|sued|class action|investigation|probe|offering|dilution|dilutive|short seller|short report|going concern|plunge[sd]?|tumble[sd]?|sinks?|slump[sd]?|recall)\b"),
    ("애널리스트", r"\b(price target|upgrade[sd]?|downgrade[sd]?|initiates|analysts?|rating|reiterates?|outperform|overweight)\b"),
]


def tag(title):
    t = title.lower()
    return [name for name, pat in TAGS if re.search(pat, t)]


def parse_rss(xml, days=14, keep=12, now=None):
    utc = datetime.timezone.utc
    now = now or datetime.datetime.now(utc)
    out, seen = [], set()
    for it in ET.fromstring(xml).iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        se = it.find("source")
        source = (se.text or "").strip() if se is not None and se.text else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].rstrip()          # 구글 뉴스는 제목 끝에 ' - 출처'를 붙임
        try:
            dt = parsedate_to_datetime(it.findtext("pubDate"))
            dt = dt.replace(tzinfo=utc) if dt.tzinfo is None else dt.astimezone(utc)
        except Exception:
            continue
        if (now - dt).days > days + 7:
            continue
        key = re.sub(r"\W+", "", title.lower())[:80]
        if not title or not link.startswith("http") or key in seen:
            continue
        seen.add(key)
        out.append({"t": title, "u": link, "s": source, "d": dt.strftime("%Y-%m-%dT%H:%MZ"), "tg": tag(title)})
    out.sort(key=lambda x: x["d"], reverse=True)
    return out[:keep]


def get_news(w, days=14, keep=12):
    q = w.get("q") or '"%s"' % (w.get("name") or w["sym"])      # watchlist.json의 "q"로 검색어를 직접 지정 가능
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": f"{q} when:{days}d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; invest-dashboard)"})
    return parse_rss(urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace"), days, keep)


def get_contract_news(w, days=180, keep=15):
    """계약 관련 보도만 따로 길게(6개월) 수집. 제목에 계약 키워드가 있는 기사만 남김."""
    base = w.get("q") or '"%s"' % (w.get("name") or w["sym"])
    q = f'{base} (contract OR awarded OR agreement OR partnership OR "task order" OR "selected by")'
    items = get_news({**w, "q": q}, days=days, keep=60)
    return [x for x in items if "계약" in x["tg"]][:keep]

# ---------- 리스크 자동 신호 (공매도·희석·현금) ----------
# 기준값은 여기서 조정: (주의 기준, 높음 기준). 현금 여력은 분기 수이고 작을수록 위험.
TH = {"short": (10, 20), "sh_chg": (5, 15), "runway": (8, 4), "offer": (1, 3), "news": (2, 5)}


def _row(df, *names):
    if df is None or getattr(df, "empty", True):
        return None
    for n in names:
        if n in df.index:
            s = df.loc[n].dropna()
            if len(s):
                return s.sort_index(ascending=False)            # 최신 분기가 앞
    return None


def get_fin(t):
    out = {}
    bs, cf = t.quarterly_balance_sheet, t.quarterly_cashflow
    sh = _row(bs, "Ordinary Shares Number", "Share Issued")
    if sh is not None and len(sh) >= 2:
        k = min(4, len(sh) - 1)                                  # 최대 4분기 전과 비교
        out["sh_chg"] = round((float(sh.iloc[0]) / float(sh.iloc[k]) - 1) * 100, 1)
        out["sh_span"] = k
    cash = _row(bs, "Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents")
    fcf = _row(cf, "Free Cash Flow")
    if cash is not None:
        out["cash"] = float(cash.iloc[0])
    if fcf is not None:
        f = [float(x) for x in fcf.iloc[:4]]
        out["fcf_q"] = round(sum(f) / len(f))                    # 분기 평균 FCF (음수 = 현금 소진)
    return out


def _up(v, th):                                                  # 클수록 위험
    return "r" if v >= th[1] else "y" if v >= th[0] else "g"


def build_risk(s):
    I, F, FL = s.get("info") or {}, s.get("fin") or {}, s.get("filings")
    items = []

    def add(k, lv, t, d=""):
        items.append({"k": k, "lv": lv, "t": t, "d": d})

    sp = I.get("short")                                          # 공매도
    if sp is None:
        add("공매도", "n", "데이터 없음")
    else:
        d = []
        if I.get("dtc") is not None: d.append(f"상환일수 {I['dtc']:.1f}일")
        a, b = I.get("sh_short"), I.get("sh_short_prior")
        if a and b: d.append(f"전월 대비 {(a / b - 1) * 100:+.0f}%")
        add("공매도", _up(sp, TH["short"]), f"유통주식의 {sp:.1f}%", " · ".join(d))

    c = F.get("sh_chg")                                          # 주식 수 증가(희석)
    if c is None:
        add("주식 수 증가", "n", "데이터 없음")
    else:
        add("주식 수 증가", _up(c, TH["sh_chg"]), f"{F.get('sh_span', 4)}분기 전 대비 {c:+.1f}%", "발행주식이 늘수록 기존 주주 지분이 희석됩니다")

    fq, cash = F.get("fcf_q"), F.get("cash")                     # 현금 여력(유상증자 가능성)
    if fq is None or cash is None:
        add("현금 여력", "n", "데이터 없음")
    elif fq >= 0:
        add("현금 여력", "g", "최근 4분기 평균 잉여현금흐름 흑자")
    else:
        rq = cash / -fq
        add("현금 여력", "r" if rq < TH["runway"][1] else "y" if rq < TH["runway"][0] else "g",
            f"현재 속도로 약 {rq:.1f}분기", f"현금·단기투자 ${cash / 1e6:,.0f}M · 분기 평균 소진 ${-fq / 1e6:,.0f}M")

    if FL is None:                                               # SEC 공시 기반
        add("증권 발행 공시", "n", "SEC 공시 없음")
        add("공시 위험 항목", "n", "SEC 공시 없음")
    else:
        its = FL.get("items") or []
        fin = [x for x in its if "자금조달" in (x.get("tg") or [])]
        add("증권 발행 공시", _up(len(fin), TH["offer"]), f"6개월간 {len(fin)}건",
            " · ".join(dict.fromkeys(x["ti"] for x in fin))[:90])
        rk = [x for x in its if "리스크" in (x.get("tg") or [])]
        add("공시 위험 항목", "r" if rk else "g", f"6개월간 {len(rk)}건",
            " · ".join(dict.fromkeys(x["ti"] for x in rk))[:90])

    rn = [x for x in (s.get("news") or []) if "리스크" in (x.get("tg") or [])]
    add("리스크 뉴스", _up(len(rn), TH["news"]), f"최근 2주 {len(rn)}건", "제목 키워드(소송·지연·희석 등) 기준 자동 분류")
    return {"items": items, "r": sum(x["lv"] == "r" for x in items), "y": sum(x["lv"] == "y" for x in items)}


# ---------- SEC 공시 (EDGAR) ----------
# SEC는 요청자를 식별하는 User-Agent를 요구합니다. 저장소 Secrets에 SEC_USER_AGENT = "이름 이메일" 형식으로 등록하세요.
SEC_UA = os.environ.get("SEC_USER_AGENT", "").strip()
_ua = SEC_UA.encode("ascii", "ignore").decode("ascii").strip()   # HTTP 헤더는 latin-1만 가능: 한글 등 제거
if SEC_UA and _ua != SEC_UA:
    print("경고: SEC_USER_AGENT에 비ASCII 문자가 있어 제거했습니다. 영문 이름으로 바꾸세요.")
SEC_UA = _ua

ITEMS_KO = {
    "1.01": "중요 계약 체결", "1.02": "중요 계약 해지", "1.03": "파산·회생 절차",
    "2.01": "자산 인수·처분 완료", "2.02": "실적 발표", "2.03": "채무 발생", "2.04": "채무 조기상환 사유 발생",
    "2.05": "구조조정 비용", "2.06": "자산 손상", "3.01": "상장 유지 요건 미달 통보", "3.02": "비등록 주식 발행(희석 가능)",
    "3.03": "주주 권리 변경", "4.01": "감사인 변경", "4.02": "재무제표 재작성 필요", "5.01": "지배권 변경",
    "5.02": "임원·이사 변경", "5.03": "정관 변경", "5.07": "주주총회 결과", "7.01": "Reg FD 공시",
    "8.01": "기타 중요 사건", "9.01": "첨부 서류",
}
FORM_KO = {
    "10-Q": "분기보고서(10-Q)", "10-K": "연간보고서(10-K)", "NT 10-Q": "분기보고서 제출 지연 통보", "NT 10-K": "연간보고서 제출 지연 통보",
    "S-1": "증권 신고서(S-1)", "S-3": "증권 신고서(S-3, 선반등록)", "S-3ASR": "증권 신고서(S-3ASR)",
    "SC 13D": "5% 이상 지분 보고(13D)", "SC 13G": "5% 이상 지분 보고(13G)",
    "SCHEDULE 13D": "5% 이상 지분 보고(13D)", "SCHEDULE 13G": "5% 이상 지분 보고(13G)",
    "6-K": "해외기업 수시공시(6-K)", "20-F": "해외기업 연간보고서(20-F)",
}
FORMS_OK = {"8-K", "10-Q", "10-K", "S-1", "S-3", "S-3ASR", "NT 10-Q", "NT 10-K", "SC 13D", "SC 13G",
            "SCHEDULE 13D", "SCHEDULE 13G", "6-K", "20-F"}
RISK_ITEMS = {"1.02", "1.03", "2.04", "2.06", "3.01", "4.01", "4.02"}
_CIK = None


def sec_get(url, data=None, headers=None):
    h = {"User-Agent": SEC_UA or "invest-dashboard (SEC_USER_AGENT not set)"}
    h.update(headers or {})
    time.sleep(0.4)                                      # SEC 권장: 초당 10건 이하
    req = urllib.request.Request(url, data=data, headers=h)
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")


def cik_for(sym, w):
    global _CIK
    if w.get("cik"):
        return int(w["cik"])
    if _CIK is None:
        j = json.loads(sec_get("https://www.sec.gov/files/company_tickers.json"))
        _CIK = {v["ticker"].upper(): int(v["cik_str"]) for v in j.values()}
    return _CIK.get(sym.upper())


def filing_tags(form, items):
    t = []
    if any(i in ("1.01", "1.02", "2.01") for i in items): t.append("계약")
    if form.startswith(("10-Q", "10-K")) or "2.02" in items: t.append("실적")
    if form.startswith(("S-1", "S-3", "424B")) or any(i in ("2.03", "3.02") for i in items): t.append("자금조달")
    if form.startswith("NT") or any(i in RISK_ITEMS for i in items): t.append("리스크")
    return t


def parse_filings(j, cik, today=None, days=180, keep=20):
    today = today or datetime.date.today()
    r = j["filings"]["recent"]
    n = len(r["accessionNumber"])
    its = r.get("items") or [""] * n
    docs = r.get("primaryDocument") or [""] * n
    cut = (today - datetime.timedelta(days=days)).isoformat()
    c90 = (today - datetime.timedelta(days=90)).isoformat()
    out, f4 = [], 0
    for i in range(n):
        form, d = r["form"][i], r["filingDate"][i]
        if form == "4":
            if d >= c90: f4 += 1                         # 내부자 거래 신고 건수만 집계
            continue
        base = form.split("/")[0]                        # 10-K/A -> 10-K
        if d < cut or not (base in FORMS_OK or base.startswith("424B")):
            continue
        items = [x.strip() for x in (its[i] or "").split(",") if x.strip()]
        acc = r["accessionNumber"][i].replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{docs[i]}"
        if base == "8-K":
            ti = " · ".join(ITEMS_KO.get(x, x) for x in items if x != "9.01") or "8-K 공시"
        elif base.startswith("424B"):
            ti = "증권 발행 설명서(424B)"
        else:
            ti = FORM_KO.get(base, base)
        if form.endswith("/A"): ti += " (정정)"
        out.append({"d": d, "f": form, "it": items, "ti": ti, "tg": filing_tags(base, items), "u": url})
    out.sort(key=lambda x: x["d"], reverse=True)
    return {"cik": cik, "f4": f4, "items": out[:keep],
            "page": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&owner=include&count=40"}


def excerpt(doc_html, item, n=300):
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", doc_html)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = re.sub(r"\s+", " ", html.unescape(t))
    m = re.search(r"Item\s*" + re.escape(item) + r"\.?\s*[^.]{0,90}?\.\s*", t, re.I)   # 'Item 1.01 제목.' 다음 본문
    if not m:
        return None
    x = t[m.end(): m.end() + n + 60].strip()
    if len(x) < 40:
        return None
    if len(x) > n:
        x = x[:n].rsplit(" ", 1)[0] + "…"
    return x


def add_excerpts(fl, warn, max_docs=5):
    today = datetime.date.today().isoformat()
    done = 0
    for it in fl["items"]:
        if done >= max_docs: break
        pick = next((i for i in ("1.01", "1.02", "2.01") if i in it["it"]), None)
        if it["f"] != "8-K" or not pick or it["d"] < (datetime.date.today() - datetime.timedelta(days=90)).isoformat():
            continue
        done += 1
        try:
            x = excerpt(sec_get(it["u"]), pick)
            if x: it["x"] = x
        except Exception as e:
            warn.append(f"공시 본문 발췌 실패({it['d']}): {type(e).__name__} {str(e)[:60]}")


def get_filings(sym, w):
    cik = cik_for(sym, w)
    if not cik:
        raise ValueError("SEC CIK를 찾지 못함(미국 상장사가 아니거나 티커 불일치)")
    return parse_filings(json.loads(sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")), cik)


# ---------- 정부 계약 (USAspending.gov, 연방 계약 수주) ----------
def parse_gov(resp, queries, keep=10):
    STOP = {"inc", "llc", "corp", "co", "the", "ltd", "lp"}
    toks = [[t for t in re.findall(r"[a-z0-9]+", q.lower()) if t not in STOP] for q in queries]
    out, seen = [], set()
    for r in resp.get("results", []):
        rn = re.findall(r"[a-z0-9]+", (r.get("Recipient Name") or "").lower())
        if not any(t and all(x in rn for x in t) for t in toks):
            continue                                     # 수신자명이 검색어와 다른(우연히 걸린) 결과 제외
        aid = r.get("Award ID")
        if aid in seen: continue
        seen.add(aid)
        gid = r.get("generated_internal_id")
        ag = " / ".join(x for x in (r.get("Awarding Agency"), r.get("Awarding Sub Agency")) if x)
        out.append({"id": aid, "r": r.get("Recipient Name"), "amt": num(r.get("Award Amount")), "s": r.get("Start Date"),
                    "e": r.get("End Date"), "ag": ag, "ds": (r.get("Description") or "")[:160],
                    "u": f"https://www.usaspending.gov/award/{gid}" if gid else None})
    out.sort(key=lambda x: x["s"] or "", reverse=True)
    return out[:keep]


def get_gov(w, years=3):
    qs = w.get("gov_q") or [w.get("name") or w["sym"]]   # 자회사 명의 계약이면 watchlist.json의 gov_q로 지정
    today = datetime.date.today()
    seen, out = set(), []
    for q in qs:
        body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": [q],
                            "time_period": [{"start_date": (today - datetime.timedelta(days=365 * years)).isoformat(),
                                             "end_date": today.isoformat()}]},
                "fields": ["Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date",
                           "Awarding Agency", "Awarding Sub Agency", "Description"],
                "sort": "Start Date", "order": "desc", "limit": 25, "page": 1}
        req = urllib.request.Request("https://api.usaspending.gov/api/v2/search/spending_by_award/",
                                     data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        for g in parse_gov(json.loads(urllib.request.urlopen(req, timeout=40).read().decode()), qs, keep=25):
            if g["id"] not in seen:
                seen.add(g["id"]); out.append(g)
    out.sort(key=lambda x: x["s"] or "", reverse=True)
    return out[:10]


# ---------- 메인 ----------
def main():
    import yfinance as yf
    warn = []
    if not SEC_UA:
        warn.append("SEC_USER_AGENT 미설정: SEC가 요청을 거부할 수 있습니다(저장소 Secrets에 '이름 이메일' 형식으로 등록)")
    wl = json.loads(pathlib.Path("watchlist.json").read_text(encoding="utf-8"))["tickers"]
    old = {}
    p = pathlib.Path("data/stocks.json")
    if p.exists():
        try:
            old = json.loads(p.read_text(encoding="utf-8")).get("stocks", {})
        except Exception:
            pass

    stocks, order = {}, []
    for w in wl:
        sym = w["sym"].strip()
        order.append(sym)
        t = yf.Ticker(sym)
        s = {"sym": sym, "name": w.get("name") or sym}

        pr = retry(lambda: get_price(t), f"{sym} 가격", warn)
        if pr is None:
            if sym in old:
                stocks[sym] = old[sym]
                warn.append(f"{sym}: 가격 수집 실패 -> 이전 값 유지(기준 {old[sym].get('asof')})")
            else:
                warn.append(f"{sym}: 가격 수집 실패, 이전 값도 없음")
            time.sleep(2)
            continue
        s.update(pr)

        info = retry(lambda: get_info(t), f"{sym} 기본정보", warn)
        s["info"] = info or {}
        if info and info.get("name") and not w.get("name"):
            s["name"] = info["name"]

        e = retry(lambda: get_earn(t), f"{sym} 분기 실적", warn)
        s["earn"] = e or []
        ed = retry(lambda: get_edates(t), f"{sym} 실적 발표일", warn, tries=2)
        s["edates"] = ed or []
        s["next_earn"] = get_next_earn(t, ed)
        s["analyst"] = get_analyst(t)
        nw = retry(lambda: get_news({**w, "name": s["name"]}), f"{sym} 뉴스", warn, tries=2)
        if nw is None:                                   # 실패(빈 목록은 정상으로 취급)
            prev = (old.get(sym) or {}).get("news")
            s["news"] = prev or []
            if prev:
                warn.append(f"{sym}: 뉴스 실패 -> 이전 값 유지")
        else:
            s["news"] = nw
        if not s["analyst"].get("pt"):
            warn.append(f"{sym}: 목표주가 없음(커버리지 부족일 수 있음)")

        cn = retry(lambda: get_contract_news({**w, "name": s["name"]}), f"{sym} 계약 뉴스", warn, tries=2)
        if cn is None:
            s["cnews"] = (old.get(sym) or {}).get("cnews")
            if s["cnews"]: warn.append(f"{sym}: 계약 뉴스 실패 -> 이전 값 유지")
        else:
            s["cnews"] = cn
        fl = retry(lambda: get_filings(sym, w), f"{sym} SEC 공시", warn, tries=2)
        if fl is None:
            s["filings"] = (old.get(sym) or {}).get("filings")
            if s["filings"]: warn.append(f"{sym}: SEC 공시 실패 -> 이전 값 유지")
        else:
            add_excerpts(fl, warn)
            s["filings"] = fl
        gv = retry(lambda: get_gov({**w, "name": s["name"]}), f"{sym} 정부 계약", warn, tries=2)
        if gv is None:
            s["gov"] = (old.get(sym) or {}).get("gov")
            if s["gov"] is not None: warn.append(f"{sym}: 정부 계약 실패 -> 이전 값 유지")
        else:
            s["gov"] = gv

        fn = retry(lambda: get_fin(t), f"{sym} 재무(주식 수·현금)", warn, tries=2)
        s["fin"] = fn if fn is not None else (old.get(sym) or {}).get("fin") or {}
        s["risk"] = build_risk(s)

        stocks[sym] = s
        time.sleep(2)

    now = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    out = {"meta": {"updated": now, "warnings": warn}, "order": order, "stocks": stocks}
    pathlib.Path("data").mkdir(exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("saved", now, list(stocks), warn)


if __name__ == "__main__":
    main()
