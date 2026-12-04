# 나만의 투자 대시보드

## 배포 순서 (Cloudflare Pages 기준, 무료)
1. GitHub에서 새 저장소를 만들고(개인 정보가 있으면 Private) 이 폴더의 파일을 모두 올립니다.
2. 저장소 → Actions 탭 → `update-data` → **Run workflow** 를 한 번 눌러 `data/data.json`을 생성합니다.
   (실패하면 로그를 확인하세요. 저장소 Settings → Actions → General 에서 "Read and write permissions"가 필요할 수 있습니다.)
3. Cloudflare 대시보드 → Workers & Pages → Create → Pages → Connect to Git → 저장소 선택.
   Build command 는 비우고, Output directory 는 `/` (루트)로 둡니다.
4. 이후 매일 오전 7시(KST)에 데이터가 갱신되고 사이트가 자동 재배포됩니다.

## 현재 상태
- 실데이터: 환율(원/달러, 엔/달러, 엔/원), 미국 10년물·3년물·3개월물, 10Y-3Y 스프레드 (FRED)
- 아직 샘플: 군중 심리, MM Bull&Bear, 지수 PER, 종목 뉴스 보드
- FRED 환율은 하루 정도 지연될 수 있습니다.

## 다음 확장
`scripts/collect.py`에서 `data` 딕셔너리에 `pe`, `tickers`, `mentions` 등 키를 추가하면 `index.html`이 자동으로 덮어씁니다.
