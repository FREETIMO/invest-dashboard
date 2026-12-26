#!/usr/bin/env python3
"""신호판 이력 기록: 매 실행마다 종목별 '자동 판정 조건'의 충족 여부를 data/signals.json 에 하루 한 줄씩 쌓는다.
공개 파일이므로 보유 수량·평단·구간 매수 계획은 절대 쓰지 않는다 (종가와 조건 충족 여부만 기록).
계산 규칙은 index.html 의 ntEval 과 같다. 런웨이는 기본 설정(최근 4분기 평균 소진, 추가 유입 0)으로 계산한다."""
import json, os, sys, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def load(p, default):
    try:
        with open(os.path.join(ROOT, p), encoding="utf-8") as f: return json.load(f)
    except Exception: return default

def cmp(v, op, x):
    return v < x if op == "<" else v <= x if op == "<=" else v > x if op == ">" else v >= x

STAR_OK = (1, 2, 3, 5)
def mood_side(x):
    m = x.get("mood")
    return "h" if m in ("열기", "과열") else "c" if m in ("위축", "폭락") else None

def fnum(a):
    return [x for x in a if isinstance(x, (int, float)) and x == x]

def ev(S, w, DATA, GAL):
    """True=충족, False=미충족, None=판정불가. 런웨이는 (충족여부, 분기수) 튜플."""
    k = w.get("kind"); px = S.get("px") or {}; V = fnum(px.get("v") or [])
    if not V: return None
    last = V[-1]; op = w.get("op")
    try:
        if k == "price": return cmp(last, op or "<=", float(w["v"]))
        if k == "drawdown":
            hi = fnum(px.get("hi") or px.get("v")); return cmp((last / max(hi) - 1) * 100, op or "<=", float(w["v"]))
        if k == "index":
            x = (DATA.get("idx") or {}).get(w.get("name") or "나스닥 종합")
            return None if not x or x.get("dd") is None else cmp(x["dd"], op or "<=", float(w["v"]))
        if k == "mood":
            it = [x for x in GAL if isinstance(x, dict) and x.get("date") and x.get("star") in STAR_OK and mood_side(x)]
            if not it: return None
            mk = max(x["date"][:7] for x in it); h = c = 0
            for x in it:
                if x["date"][:7] == mk:
                    if mood_side(x) == "h": h += x["star"]
                    else: c += x["star"]
            return cmp(h - c, op or "<", float(w.get("v", 0)))
        if k == "mkt":
            nm = w.get("name") or "VIX"
            m = next((x for x in DATA.get("market") or [] if nm in str(x.get("name", ""))), None)
            if not m or m.get("cur") is None: return None
            val = m["cur"]
            if w.get("z"):
                if not (m.get("std") or 0) > 0 or m.get("avg") is None: return None
                val = (m["cur"] - m["avg"]) / m["std"]
            return cmp(val, op or ">=", float(w["v"]))
        if k == "runway":
            F = S.get("fin") or {}
            if F.get("cash") is None: return None
            fq = F.get("fcf_q")
            if fq is None: return None
            if fq >= 0: return (True, 99.0)
            q = F["cash"] / -fq
            return (cmp(q, op or ">=", float(w["v"])), q)
        if k == "backlog":
            rh = (S.get("rpo") or {}).get("hist") or []; bh = (S.get("bl") or {}).get("hist") or []
            def chg(H):
                if len(H) < 2: return None
                a, b = float(H[-1]["v"]), float(H[-2]["v"]); return (a / b - 1) * 100 if b > 0 else None
            cb, cr = chg(bh), chg(rh); thr = float(w.get("v", 0))
            if cb is not None: return cmp(cb, op or ">=", thr)
            if cr is None: return None
            ok = cmp(cr, op or ">=", thr)
            return None if (cr < 0 and bh) else ok
        if k == "nolow":
            vs = fnum(px.get("lo") or px.get("v")); n = int(w.get("n") or 20)
            if len(vs) < n + 5: return None
            lo = min(vs); ago = len(vs) - 1 - (len(vs) - 1 - vs[::-1].index(lo))
            return ago >= n
        if k == "vol":
            v, a = S.get("vol"), S.get("avgvol")
            if not (v and a and v > 0 and a > 0): return None
            return cmp(v / a * 100, op or "<=", float(w["v"]))
        if k == "ret":
            n = int(w.get("n") or 20)
            if len(V) <= n: return None
            return cmp((V[-1] / V[-1 - n] - 1) * 100, op or ">=", float(w["v"]))
        if k == "shares":
            c = (S.get("fin") or {}).get("sh_chg")
            return None if c is None else cmp(c, op or ">=", float(w["v"]))
    except Exception:
        return None
    return None  # manual / date / gain 등은 기록하지 않음

def main():
    notes = load("notes.json", {}); stocks = (load("data/stocks.json", {}) or {}).get("stocks") or {}
    DATA = load("data/data.json", {}); GAL = load("gallery.json", [])
    if isinstance(GAL, dict): GAL = GAL.get("items") or GAL.get("photos") or []
    out = load("data/signals.json", {})
    if not isinstance(out, dict): out = {}
    n = 0
    for sym, N in notes.items():
        if sym.startswith("_") or not isinstance(N, dict): continue
        S = stocks.get(sym); trig = N.get("triggers") or []
        if not S or not (N.get("signal") or {}).get("groups"): continue
        V = fnum((S.get("px") or {}).get("v") or []); D = (S.get("px") or {}).get("d") or []
        if not V or not D: continue
        day = D[-1]                      # 마지막 거래일 기준으로 한 줄 (같은 날 여러 번 돌아도 덮어씀)
        t = {}; rq = None
        for o in trig:
            w = o.get("when")
            if not o.get("id") or not w or w.get("kind") in (None, "date", "gain"): continue
            r = ev(S, w, DATA, GAL)
            if r is None: continue
            if isinstance(r, tuple): r, rq = int(bool(r[0])), round(r[1], 2)
            t[o["id"]] = 1 if r else 0
        row = {"d": day, "c": round(V[-1], 4), "t": t}
        if rq is not None: row["rq"] = rq
        L = [x for x in out.get(sym, []) if x.get("d") != day]; L.append(row); L.sort(key=lambda x: x["d"])
        out[sym] = L; n += 1
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    with open(os.path.join(ROOT, "data/signals.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"signals: {n}종목 기록")

if __name__ == "__main__":
    try: main()
    except Exception as e:
        print("signals 실패:", e); sys.exit(0)
