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
- 주식 탭(실데이터, `data/stocks.json`): 가격·차트·52주 범위·시총·PER·공매도 비율·분기 실적·애널리스트 목표주가 (야후 파이낸스)
- 종목 뉴스: 구글 뉴스 RSS 최근 2주 헤드라인(제목·링크만, 키워드 자동 분류)
- SEC 공시(EDGAR): 최근 6개월 8-K·10-Q/10-K·증권 발행·지분 보고, 내부자 거래(Form 4) 건수
- 계약 카드: 정부 계약(USAspending, 최근 3년) + 8-K 중요 계약 공시 + 계약 관련 보도(구글 뉴스, 최근 6개월)를 날짜순으로 통합
- 아직 준비 중: 리스크
- FRED 환율은 하루 정도 지연될 수 있습니다.

## 다음 확장
`scripts/collect.py`에서 `data` 딕셔너리에 `pe`, `tickers`, `mentions` 등 키를 추가하면 `index.html`이 자동으로 덮어씁니다.

## 관심종목 추가/변경
저장소 루트의 `watchlist.json`에 티커를 한 줄 추가하고 Actions에서 `update-data`를 실행하면 주식 탭에 탭이 늘어납니다.
종목 데이터는 `scripts/collect_stocks.py`가 `data/stocks.json`으로 따로 저장합니다(매크로 `data.json`과 분리).
종목 가격 수집이 실패하면 이전 값을 유지하고 화면 하단 '수집 경고'에 표시됩니다.

### 뉴스 검색어 바꾸기
기본 검색어는 `"회사명"`(따옴표 포함)입니다. 다른 회사 기사가 섞이면 `watchlist.json`에서 종목별로 `q`를 지정하세요.
예: `{"sym": "FLY", "name": "Firefly Aerospace", "q": "\"Firefly Aerospace\" OR \"Firefly Alpha\""}`

### 계약·공시 설정
- **SEC_USER_AGENT (필수 권장)**: SEC는 요청자를 식별하는 값을 요구합니다. 저장소 Settings → Secrets and variables → Actions → New repository secret 에서
  이름 `SEC_USER_AGENT`, 값 `홍길동 myemail@example.com` 처럼 등록하세요. 없으면 SEC가 요청을 거부할 수 있습니다.
- **gov_q**: 정부 계약이 자회사 명의면 `watchlist.json`에서 종목별로 지정합니다. 예: `"gov_q": ["AST & Science"]`
- **cik**: 티커로 회사를 못 찾으면 `"cik": 1234567` 처럼 직접 지정할 수 있습니다.
