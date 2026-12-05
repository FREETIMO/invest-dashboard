"""마지막 점검 단계: data/health_*.json 에 실패 항목이 있으면 종료 코드 1로 워크플로를 빨간 실패로 표시한다."""
import json, pathlib, sys

bad = []
for f in sorted(pathlib.Path("data").glob("health_*.json")):
    try:
        h = json.loads(f.read_text(encoding="utf-8"))
    except Exception as e:
        bad.append(f"{f.name}: 읽기 실패 ({e})")
        continue
    if not h.get("ok", True):
        bad.append(f"{f.name}: " + ", ".join(h.get("failed") or ["원인 불명"]))
    print(f.name, "OK" if h.get("ok", True) else "FAIL", h.get("run", ""))
if bad:
    print("수집 실패:\n - " + "\n - ".join(bad))
    sys.exit(1)
