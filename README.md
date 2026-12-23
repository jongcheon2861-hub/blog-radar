# 블로그 레이더 — 수익형 공개 웹 패키지

**네이버 블로그 · 티스토리 · 기타 웹(RSS/Atom) 블로그**를 주소나 아이디로 입력하면 최신 글 20개씩 **노출중 · 색인대기 · 미노출** 상태를 점검하고,
네이버 블로그는 네이버 블로그 레이더 100점(분량 · 이미지 · 키워드 · 마크다운 기호 · D.I.A.+), 티스토리 · 웹 블로그는 구글·다음 SEO 100점(제목 · 분량 · 문서 구조 · 링크·신뢰 · 이미지·메타 · 리치 스니펫·최신성)으로 무료 진단하는 공개 웹사이트 패키지입니다.

- 지원 플랫폼: `자동 감지` · `네이버`(`blog.naver.com/<id>` 또는 아이디) · `티스토리`(`<name>.tistory.com`, `/rss`) · `기타 웹(RSS)`(blogger · WordPress 등 RSS/Atom 피드 자동 탐색)

- 프론트엔드: `public/` 정적 파일 (HTML · CSS · 바닐라 JS, 다크 모드 대응)
- 백엔드: `api/index.py` (Flask, Vercel 서버리스 / Render·로컬 gunicorn 겸용)
- 수익화 준비: `public/index.html` 상단 `AD_CONFIG` 한 곳에 **Google AdSense** 또는 **Kakao AdFit** ID만 넣으면 광고 슬롯이 켜집니다. 비어 있으면 광고 영역이 자동으로 숨겨집니다.
- 광고 승인 대비: 가이드 · 칼럼 11편 + `about.html` · `privacy.html` · `terms.html` + `robots.txt` · `sitemap.xml` 포함
- 성장 · 미션 탭: 10단계 등급 로드맵(입문 → 최적 3+, 참고용 추정 지표), 소통이 블로그 성장에 주는 효과 안내, 일일 성장 미션 체크리스트(7개 · localStorage · 한국 시간 자정 초기화 · 연속 달성 일수)

---

## 1. 폴더 구조

```
deploy/blog-radar-web/
├─ api/
│  └─ index.py          # Flask API (/api/blog, /api/posts, /api/check-index, /api/post, /api/health — 네이버·티스토리·웹 RSS 멀티플랫폼) + 정적 서빙
├─ public/
│  ├─ index.html        # 메인 웹앱 (AD_CONFIG · 5개 탭 · 가이드 칼럼 11편 · 등급 로드맵 · 일일 미션)
│  ├─ about.html        # 서비스 소개
│  ├─ privacy.html      # 개인정보처리방침 (쿠키 · 광고 고지 포함)
│  ├─ terms.html        # 이용약관 (비공식 진단 추정치 면책 포함)
│  ├─ pages.css         # 소개/약관 페이지 공용 스타일
│  ├─ robots.txt
│  ├─ sitemap.xml
│  ├─ ads.txt           # 애드센스 게시자 ID
│  ├─ favicon.svg
│  └─ og-cover.png      # SNS 공유 미리보기 이미지 (1200×630)
├─ requirements.txt     # Flask>=3.0, requests>=2.31, gunicorn>=21.2
├─ vercel.json          # Vercel 라우팅 (/api/* → api/index.py, 나머지 → public/)
├─ render.yaml          # Render 무료 웹 서비스 (gunicorn api.index:app)
├─ .gitignore
└─ README.md
```

---

## 2. 로컬에서 실행해 보기

```bash
cd deploy/blog-radar-web
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 개발 서버 (http://127.0.0.1:5000)
python api/index.py

# 또는 Render와 같은 방식으로
gunicorn api.index:app --bind 0.0.0.0:8000 --workers 2 --threads 4 --timeout 60
```

동작 확인:

- `GET /api/health` → `{"ok": true, "service": "blog-radar", ...}`
- 브라우저에서 `http://127.0.0.1:5000/` 접속 → 블로그 아이디 입력 후 조회

캐시(SQLite)는 기본적으로 프로젝트 폴더의 `blog_radar.db` 에 생성되며, `DATA_DIR` 환경 변수로 위치를 바꿀 수 있습니다.
서버리스(Vercel)에서는 자동으로 `/tmp/blog_radar.db` 를 사용합니다.

---

## 3. GitHub 업로드 → Vercel / Render 배포

### 3-1. GitHub 저장소에 올리기

```bash
cd deploy/blog-radar-web
git init
git add .
git commit -m "feat: 블로그 레이더 공개 웹 패키지"
git branch -M main
git remote add origin https://github.com/<내-계정>/<저장소-이름>.git
git push -u origin main
```

> `blog_radar.db`, `.venv`, `.vercel` 는 `.gitignore` 로 제외되어 있습니다.

### 3-2. Vercel 배포 (권장 · 무료)

1. `vercel.com` 로그인 → **Add New → Project** → GitHub 저장소 선택
2. Framework Preset: **Other** (Build Command·Output Directory 는 비워 두고 그대로 배포)
3. `vercel.json` 이 자동으로:
   - `/api/(.*)` 요청 → `api/index.py` (Python 서버리스 함수)
   - 그 외 모든 경로 → `public/` 정적 파일
   을 라우팅합니다.
4. 배포 후 `https://<프로젝트>.vercel.app/api/health` 와 `/` 화면을 확인합니다.
5. Settings → Domains 에서 원하는 도메인을 연결합니다.

### 3-3. Render 배포 (대안 · 무료)

1. `render.com` → **New → Blueprint** → 저장소 선택 → `render.yaml` 자동 인식
   (또는 **New → Web Service** 로 직접 생성: Runtime `Python`, Build `pip install -r requirements.txt`,
   Start `gunicorn api.index:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 60`, Health Check `/api/health`)
2. 무료 플랜은 일정 시간 미접속 시 잠들었다가 첫 요청에 깨어납니다(콜드 스타트).
3. 배포 후 `https://<서비스>.onrender.com/api/health` 로 상태를 확인합니다.

---

## 4. 배포 도메인 · 운영 정보 반영 현황

공개 주소는 `https://blog-radar-tau.vercel.app` 이며, 아래 값들은 이미 각 파일에 반영되어 있습니다.

| 파일 | 반영된 내용 |
| --- | --- |
| `public/index.html` | `<link rel="canonical">`, `og:url`, `og:image`, `twitter:image` → `https://blog-radar-tau.vercel.app`, Google Search Console 소유권 확인 메타 태그 |
| `public/about.html` | `canonical`, `og:url`, `og:image` |
| `public/privacy.html` | `canonical`, `og:url`, `og:image`, 문의처 `jongcheon2861@gmail.com` |
| `public/terms.html` | `canonical`, `og:url`, `og:image`, 문의처 `jongcheon2861@gmail.com` |
| `public/robots.txt` | `Sitemap: https://blog-radar-tau.vercel.app/sitemap.xml` |
| `public/sitemap.xml` | 모든 `<loc>` → `https://blog-radar-tau.vercel.app/...` |
| `public/ads.txt` | 애드센스 게시자 ID `pub-4409875039737384` |

도메인을 바꿀 때는 위 파일들에서 `blog-radar-tau.vercel.app` 을 새 도메인으로 모두 바꿔 주세요.
배포 후에는 검색 서비스의 웹마스터 도구에 사이트를 등록하고 `https://blog-radar-tau.vercel.app/sitemap.xml` 을 제출하면 색인이 빨라집니다.

---

## 5. 광고 설정 (애드센스 / 애드핏)

`public/index.html` 맨 위의 `AD_CONFIG` 블록 **한 곳만** 수정하면 됩니다.

```js
window.AD_CONFIG = {
  adsense: {
    client: "ca-pub-1234567890123456",   // 애드센스 게시자 ID
    slots: {
      top: "1111111111",                 // 상단 배너 슬롯 ID
      bottom: "2222222222",              // 하단 배너 슬롯 ID
      guide: "3333333333"                // 가이드 · 칼럼 탭 하단 슬롯 ID
    }
  },
  adfit: {
    units: {
      top: "DAN-xxxxxxxxxxxxxxxx",       // 카카오 애드핏 광고 단위 ID
      bottom: "",
      guide: ""
    }
  }
};
```

- **AdSense**: `client`(필수) + 위치별 `slots` 값을 채우면 해당 위치에 광고가 표시됩니다. 페이지에 `adsbygoogle.js` 스크립트가 자동으로 1회 로드됩니다.
- **AdFit**: `units` 에 광고 단위 ID(`DAN-...`)를 넣으면 해당 위치에 애드핏 광고가 표시됩니다. 광고 단위 크기는 기본 `320×100` 입니다.
- 같은 위치에 AdSense 와 AdFit 이 모두 있으면 **AdSense 를 먼저** 사용합니다.
- 값을 비워 둔 위치는 `.ad-slot` 이 `display:none` 상태로 남아 **빈 박스나 깨진 영역이 생기지 않으며**, 외부 광고 스크립트도 로드되지 않습니다.
- 광고 위치는 총 3곳입니다: `top`(히어로 아래), `bottom`(푸터 위), `guide`(가이드 · 칼럼 탭 하단). 광고는 화면에 보일 때만 지연 로드됩니다.
- 광고 코드는 애드센스/애드핏 **본인 계정의 정상 ID만** 사용하세요. 타인의 광고 코드나 승인 전 테스트 코드는 넣지 마세요.
- 광고 게재를 시작하면 `public/privacy.html` 제4항과 `public/ads.txt` 도 실제 사용하는 사업자에 맞게 갱신하세요.

---

## 6. 성장 · 미션 탭

`public/index.html` 의 네 번째 탭입니다.

- **등급 로드맵 (10단계)**: `입문` → `일반` → `준최적 1~5` → `최적 1~3+` 순으로 낮은 단계부터 표시합니다. 로드맵은 **네이버 공식 등급이 아닌 참고용 추정 지표**임을 화면 곳곳에 명시했습니다.
- **현재 위치**: 히어로(블로그 요약)의 미니 로드맵, `포스팅 점검` 탭 상단의 `내 등급 위치` 카드(성장 · 미션으로 바로 가는 버튼), `성장 · 미션` 탭의 전체 로드맵에서 `X / 10단계` 와 현재 단계를 강조 표시합니다.
- **다음 단계 기준**: 일 방문자 · 누적 포스팅 · 최근 30일 발행 · 주제 집중도 · 소통·체류 지표를 다음 단계 기준과 현재 값으로 비교해 `충족 / 보완 필요 / 직접 확인` 배지로 보여 줍니다. 최고 단계(`최적 3+`) 미리보기도 함께 표시합니다.
- **소통 효과 카드**: 체류시간·재방문 신호, 신뢰도·주제 네트워크(C-Rank 관점), 노출·확산 가속, 주의할 점(복붙 댓글·도배 위험)을 정리했습니다.
- **일일 성장 미션 7개**: 포스팅 발행 / 이웃 글 공감 / 진정성 있는 댓글 / 내 글 답글 / 이웃·서로이웃 소통 / 노출 점검 / 이전 글 내부링크·품질 보강. 브라우저 `localStorage` 키 `blog_radar_daily_mission_v1` 에 한국 시간 날짜(`YYYY-MM-DD`) 별로 저장되며, 날짜가 바뀌면 자동으로 새로 시작됩니다. 7개를 모두 채우면 `완료 7 / 7` 배지와 `연속 달성 N일` 이 표시됩니다.
- **등급 매핑**: 백엔드 `api/index.py` 의 `GRADE_TIERS`(점수 구간 92/84/76/68/60/52/44/36/24/0)와 프론트엔드의 `TIER_LADDER` 가 같은 이름·구간을 사용합니다. `/api/blog` 와 `/api/post` 응답에 `grade`(`<등급> 추정`) · `grade_tier`(1~10) · `grade_name` 이 포함됩니다.

---

## 7. API 요약

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/api/health` | 상태 확인 (`{"ok": true, "service": "blog-radar"}`) |
| GET | `/api/blog?id=<주소 또는 아이디>&platform=<auto\|naver\|tistory\|web>` | 블로그 개요·카테고리 집중도·제목 키워드 + 1페이지(20개) 글 목록 + `platform` · `seo_profile`(`naver`\|`google_daum`) · `grade`·`grade_tier`(1~10)·`grade_name`·`percentile`. `&force=1` 로 캐시 무시 |
| GET | `/api/posts?id=<주소 또는 아이디>&platform=<...>&page=<페이지>` | 해당 페이지 글 20개 (네이버는 `PostTitleListAsync.naver`, 티스토리·웹은 RSS/Atom 피드 항목을 20개씩 페이지네이션) |
| POST | `/api/check-index` | `{ "blog_id": "...", "platform": "...", "items": [{ "log_no", "title", "url", "ts", "is_fresh", "search_yn" }] }` 최대 5개씩 → `{ "results": { "<log_no>": { "status": "노출중\|색인대기\|미노출", "rank", "note" } } }` |
| GET | `/api/post?blog_id=<ID>&log_no=<번호>&platform=<...>&url=<글주소>&kw=<키워드>` | 개별 글 본문 정밀진단. 네이버는 네이버 블로그 레이더 100점(`seo_profile: "naver"`), 티스토리·웹은 실제 글 HTML을 읽어 구글·다음 SEO 100점(`seo_profile: "google_daum"`, `categories` · `checks` · `fixes` · `total_score`) |

- 상태 표기는 `노출중` · `색인대기` · `미노출` 세 가지로만 반환합니다.
- 티스토리 · 웹 블로그 조회는 공인 호스트 · 표준 포트(80/443)만 허용하는 SSRF 가드(`_validate_public_url` · `_safe_get`)를 거칩니다. 내부 IP · localhost · 사설 주소는 400으로 거부됩니다.
- 웹 블로그(`web`)는 입력 주소의 홈페이지 HTML에서 `<link rel="alternate" type="application/rss+xml|atom+xml">` 를 찾고, 없으면 `/rss`, `/rss.xml`, `/feed`, `/atom.xml`, `/feeds/posts/default?alt=rss` 등 일반 경로를 차례로 살펴봅니다.
- 티스토리 RSS는 최신 글 일부(보통 10개 내외)만 제공되므로 목록·개요 수치도 피드에 공개된 글을 기준으로 집계합니다.
- 응답은 SQLite 캐시로 잠시 저장됩니다 (글 목록 3분, 블로그 개요 5분, 노출 검사 10분).
- 공개 서버 보호를 위해 IP 기준 속도 제한이 있습니다 (`/api/blog` 60회/분, `/api/posts` 120회/분, `/api/check-index` 60회/분, `/api/post` 60회/분). 테스트 중에는 환경 변수 `RATE_LIMIT_DISABLED=1` 로 끌 수 있습니다.
- 환경 변수: `DATA_DIR` (캐시 폴더), `RATE_LIMIT_DISABLED=1` (속도 제한 해제), `PORT` (로컬 실행 포트)

---

## 8. 주의 사항

- 블로그 레이더는 **네이버와 무관한 비공식 진단 도구**입니다. 노출 상태와 점수·등급은 공개 정보와 검색 결과를 바탕으로 한 참고용 추정치이며 공식 지표가 아닙니다.
- 공개된 블로그 정보만 조회하며, 블로그 로그인 정보나 비밀번호를 요구하지 않습니다.
- 외부 사이트 언급·외부 링크는 사이트 어디에도 넣지 않았습니다. 가이드 · 칼럼 콘텐츠를 수정할 때에도 다른 블로그 분석 사이트 이름이나 외부 링크를 넣지 마세요.
- 개인 이름 · 핸들 같은 개인정보는 포함되어 있지 않으며, 운영 문의처는 `jongcheon2861@gmail.com` 입니다 (`privacy.html` · `terms.html`).
- 네이버 · 티스토리 등 플랫폼의 글 목록·RSS·검색 결과 구조가 바뀌면 일부 API가 동작하지 않을 수 있습니다. 그 경우 `api/index.py` 의 조회부를 최신 구조에 맞게 조정하세요.
