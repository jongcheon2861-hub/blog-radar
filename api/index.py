"""블로그 레이더 공개 웹 API (Flask).

네이버 블로그의 공개 정보(글 목록 · RSS · 본문 구조)를 실시간으로 조회해
노출 상태(노출중 / 색인대기 / 미노출)와 SEO · D.I.A.+ 점검 결과를 돌려줍니다.

- Vercel: vercel.json 이 /api/(.*) 요청을 이 파일(api/index.py)의 Flask app 으로 보냅니다.
- Render / 로컬: gunicorn api.index:app 으로 실행하면 public/ 정적 파일도 함께 서빙합니다.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter

import requests
from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
app.json.ensure_ascii = False

UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

COMMERCIAL_WORDS = [
    "무료", "최저가", "공짜", "100%", "보장", "수익", "상담",
    "문의", "전화", "클릭", "지금 바로", "마감 임박", "특가",
    "이벤트", "대박", "무조건",
]

SPECIAL_TITLE_RE = re.compile(r"[^\w\sㄱ-ㅎㅏ-ㅣ가-힣]")
MARKDOWN_PATTERNS = [
    ("표 구분선(|---|)", re.compile(r"\|[\s:\-]{2,}\|")),
    ("굵게(**텍스트**)", re.compile(r"\*\*[^*\n]{1,40}\*\*")),
    ("제목 기호(##)", re.compile(r"(?m)^#{1,6}\s+")),
    ("인라인 코드(`코드`)", re.compile(r"`[^`\n]{1,40}`")),
    ("인용 기호(>)", re.compile(r"(?m)^>\s+")),
]

STOPWORDS = {
    "있다", "있는", "있습니다", "합니다", "하는", "되는", "됩니다", "입니다",
    "그리고", "하지만", "그래서", "그런데", "또는", "때문", "경우", "통해",
    "대한", "위한", "대해", "관련", "이상", "이하", "정도", "가능", "확인",
    "방법", "정리", "내용", "부분", "정보", "가지", "가장", "정말", "바로",
    "함께", "이번", "오늘", "내일", "지금", "먼저", "다음", "이유", "하나",
    "것입니다", "하세요", "보세요", "해결", "기준", "안내", "총정리",
    "달라지는", "알아보겠습니다", "알아볼게요", "추천", "비교", "차이",
    "수", "것", "등", "및", "더", "잘", "안", "못", "좀", "꼭", "또", "다",
}

PER_PAGE = 20
POINTLESS_SUFFIXES = {"postview", "postlist", "prologue", "postwrite", "redirect"}


# ---------------------------------------------------------------------------
# 캐시 저장소 (SQLite) — 서버리스에서는 /tmp, 그 외에는 DATA_DIR 또는 프로젝트 폴더
# ---------------------------------------------------------------------------

_DB_FILE: str | None = None
_DB_LOCK = threading.Lock()


def _db_path() -> str:
    global _DB_FILE
    if _DB_FILE:
        return _DB_FILE
    with _DB_LOCK:
        if _DB_FILE:
            return _DB_FILE
        env_dir = (os.environ.get("DATA_DIR") or "").strip()
        candidates: list[str] = []
        if env_dir:
            candidates.append(os.path.join(env_dir, "blog_radar.db"))
        if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
            candidates.append("/tmp/blog_radar.db")
        candidates.append(os.path.join(BASE_DIR, "blog_radar.db"))
        candidates.append("/tmp/blog_radar.db")
        for path in candidates:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "a", encoding="utf-8"):
                    pass
                _DB_FILE = path
                return path
            except OSError:
                continue
        _DB_FILE = "/tmp/blog_radar.db"
        return _DB_FILE


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=5)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cache (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    return conn


def _cache_get(key: str, max_age_s: int):
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value, updated_at FROM cache WHERE key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        val, ts = row
        if int(dt.datetime.now().timestamp()) - int(ts) > max_age_s:
            return None
        return json.loads(val)
    except Exception:
        return None


def _cache_set(key: str, value) -> None:
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cache (key, value, updated_at) VALUES (?, ?, ?)",
                (key, json.dumps(value, ensure_ascii=False), int(dt.datetime.now().timestamp())),
            )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 가벼운 요청 속도 제한 (공개 서버 보호용, IP 기준)
# ---------------------------------------------------------------------------

_RATE_LOCK = threading.Lock()
_RATE_HITS: dict[str, list[float]] = {}


def _client_key() -> str:
    ip = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if not ip:
        ip = request.headers.get("X-Real-IP") or request.remote_addr or "unknown"
    return ip


def _rate_limited(bucket: str, limit: int, window_s: int = 60) -> bool:
    if os.environ.get("RATE_LIMIT_DISABLED") == "1":
        return False
    now = time.monotonic()
    key = f"{bucket}:{_client_key()}"
    with _RATE_LOCK:
        hits = [t for t in _RATE_HITS.get(key, []) if now - t < window_s]
        if len(hits) >= limit:
            _RATE_HITS[key] = hits
            return True
        hits.append(now)
        _RATE_HITS[key] = hits
        if len(_RATE_HITS) > 2000:
            for old_key in list(_RATE_HITS.keys())[:500]:
                _RATE_HITS.pop(old_key, None)
    return False


def _rate_response():
    return (
        jsonify(ok=False, error="요청이 너무 많아요. 잠시 후 다시 시도해 주세요."),
        429,
    )


# ---------------------------------------------------------------------------
# 유틸리티
# ---------------------------------------------------------------------------

def normalize_blog_id(raw: str) -> str:
    s = (raw or "").strip()[:200]
    if not s:
        return ""
    if "naver.com" in s.lower():
        m = re.search(r"blogId=([a-zA-Z0-9_-]+)", s)
        if m:
            return m.group(1)
        m = re.search(r"blog\.naver\.com/([a-zA-Z0-9_-]+)", s)
        if m and m.group(1).lower() not in POINTLESS_SUFFIXES:
            return m.group(1)
        return ""
    m2 = re.fullmatch(r"[a-zA-Z0-9_-]{2,40}", s)
    return m2.group(0) if m2 else ""


def _strip_tags(text: str) -> str:
    s = re.sub(r"<script[\s\S]*?</script>", " ", text, flags=re.I)
    s = re.sub(r"<style[\s\S]*?</style>", " ", s, flags=re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(p|div|li|h[1-6]|tr)>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _extract_tokens(text: str) -> list[str]:
    words = re.findall(r"[가-힣a-zA-Z0-9]{2,}", text or "")
    out = []
    for w in words:
        wl = w.lower()
        if wl in STOPWORDS:
            continue
        if re.fullmatch(r"\d+", wl):
            continue
        if len(wl) > 12:
            continue
        out.append(w)
    return out


def _check_title_rules(title: str) -> dict:
    clean = (title or "").strip()
    specials = sorted(set(SPECIAL_TITLE_RE.findall(clean)))
    length = len(clean)
    return {
        "length": length,
        "length_ok": 12 <= length <= 45,
        "special_chars": specials,
        "special_ok": len(specials) == 0,
    }


def _parse_pubdate(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    for fmt in (
        "%a, %d %b %Y %H:%M:%S %z",
        "%a, %d %b %Y %H:%M:%S %Z",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            d = dt.datetime.strptime(raw.strip(), fmt)
            if d.tzinfo is not None:
                d = d.astimezone(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)
            return d
        except Exception:
            continue
    return None


def _is_fresh_label(add_date: str) -> bool:
    s = (add_date or "").strip()
    return any(tok in s for tok in ("방금", "분 전", "시간 전"))


# 등급 로드맵 (10단계, 낮은 순 → 높은 순).
# 네이버가 공개한 공식 등급이 아니라 공개 글 정보를 바탕으로 한 참고용 추정 지표입니다.
# 프론트엔드(public/index.html)의 TIER_LADDER 와 같은 이름·점수 구간을 사용합니다.
GRADE_TIERS: list[tuple[int, str]] = [
    (92, "최적 3+"),
    (84, "최적 2"),
    (76, "최적 1"),
    (68, "준최적 5"),
    (60, "준최적 4"),
    (52, "준최적 3"),
    (44, "준최적 2"),
    (36, "준최적 1"),
    (24, "일반"),
    (0, "입문"),
]

GRADE_PERCENTILES: dict[str, str] = {
    "최적 3+": "최상위권 추정",
    "최적 2": "상위 5%권 추정",
    "최적 1": "상위 10%권 추정",
    "준최적 5": "상위 20%권 추정",
    "준최적 4": "상위 30%권 추정",
    "준최적 3": "상위 40%권 추정",
    "준최적 2": "평균권",
    "준최적 1": "평균 진입",
    "일반": "성장기",
    "입문": "보완 필요",
}


def _grade_tier(score: int) -> tuple[int, str, str]:
    """점수(0~100)를 10단계 등급 로드맵의 (단계, 이름, 참고 구간)으로 변환."""
    s = max(0, min(100, int(round(score or 0))))
    for idx, (cut, name) in enumerate(GRADE_TIERS):
        if s >= cut:
            return 10 - idx, name, GRADE_PERCENTILES[name]
    return 1, "입문", GRADE_PERCENTILES["입문"]


def _estimate_grade(score: int) -> tuple[str, str]:
    """기존 호출부 호환용: ("<등급명> 추정", 참고 구간) 형태로 반환."""
    _, name, percentile = _grade_tier(score)
    return f"{name} 추정", percentile


# ---------------------------------------------------------------------------
# 네이버 블로그 공개 데이터 조회
# ---------------------------------------------------------------------------

def fetch_blog_posts_page(blog_id: str, page: int = 1, per_page: int = PER_PAGE, force: bool = False) -> dict:
    page = max(1, int(page))
    cache_key = f"page:{blog_id}:{page}:{per_page}"
    if not force:
        cached = _cache_get(cache_key, max_age_s=180)
        if cached:
            return cached

    try:
        resp = requests.get(
            "https://blog.naver.com/PostTitleListAsync.naver",
            params={
                "blogId": blog_id,
                "viewdate": "",
                "currentPage": page,
                "categoryNo": 0,
                "parentCategoryNo": 0,
                "countPerPage": per_page,
            },
            headers={
                "User-Agent": UA_DESKTOP,
                "Referer": f"https://blog.naver.com/PostList.naver?blogId={blog_id}",
            },
            timeout=6,
        )
    except requests.RequestException:
        raise ValueError("포스팅 목록을 불러오는 중 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.")
    if resp.status_code != 200:
        raise ValueError(f"포스팅 목록 조회 실패 (HTTP {resp.status_code})")

    # 가끔 작은따옴표가 \\' 로 이스케이프되어 내려오는 경우를 정리
    cleaned = resp.text.replace(r"\'", "'")
    try:
        payload = json.loads(cleaned)
    except Exception:
        raise ValueError("포스팅 목록 응답을 해석할 수 없습니다. 잠시 후 다시 시도해 주세요.")
    if payload.get("resultCode") != "S":
        raise ValueError(payload.get("resultMessage") or "블로그 글 목록을 불러올 수 없습니다.")

    total_count = int(payload.get("totalCount") or 0)
    total_pages = max(1, math.ceil(total_count / per_page)) if total_count else 1
    raw_list = payload.get("postList") or []
    posts = []

    for item in raw_list:
        log_no = str(item.get("logNo") or "")
        raw_title = str(item.get("title") or "")
        title = html.unescape(urllib.parse.unquote_plus(raw_title)).strip()
        add_date = str(item.get("addDate") or "").strip()
        is_fresh = _is_fresh_label(add_date)
        search_yn = str(item.get("searchYn", "true")).lower() != "false"
        is_blocked = int(item.get("isPostBlocked") or 0) == 1
        is_not_open = str(item.get("isPostNotOpen") or "0") == "1"
        t_chk = _check_title_rules(title)

        posts.append(
            {
                "log_no": log_no,
                "title": title,
                "short_date": add_date,
                "is_fresh": is_fresh,
                "search_yn": search_yn,
                "is_blocked": is_blocked,
                "is_not_open": is_not_open,
                "title_len": t_chk["length"],
                "title_specials": t_chk["special_chars"],
                "title_ok": t_chk["length_ok"] and t_chk["special_ok"],
            }
        )

    out = {
        "blog_id": blog_id,
        "page": page,
        "per_page": per_page,
        "total_count": total_count,
        "total_pages": total_pages,
        "posts": posts,
    }
    _cache_set(cache_key, out)
    return out


def fetch_blog_overview(blog_id: str, force: bool = False) -> dict:
    cache_key = f"overview:{blog_id}"
    if not force:
        cached = _cache_get(cache_key, max_age_s=300)
        if cached:
            return cached

    url = f"https://rss.blog.naver.com/{urllib.parse.quote(blog_id)}.xml"
    try:
        resp = requests.get(url, headers={"User-Agent": UA_DESKTOP}, timeout=6)
    except requests.RequestException:
        raise ValueError("블로그 정보를 불러오는 중 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.")
    if resp.status_code != 200:
        raise ValueError(f"블로그 정보 조회 실패 (HTTP {resp.status_code}). 블로그 아이디를 확인해 주세요.")

    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError:
        raise ValueError("블로그 정보를 읽을 수 없습니다. 블로그 아이디를 확인해 주세요.")
    ch = root.find("./channel")
    if ch is None:
        raise ValueError("블로그 정보를 읽을 수 없습니다.")

    blog_title = (ch.findtext("title") or blog_id).strip()
    blog_desc = _strip_tags(ch.findtext("description") or "")
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)
    items_raw = ch.findall("item")

    cat_counter: Counter[str] = Counter()
    dates: list[dt.datetime] = []
    title_special_count = 0
    recent_30d = 0
    recent_7d = 0
    kw_counter: Counter[str] = Counter()

    for idx, item in enumerate(items_raw[:50]):
        t = (item.findtext("title") or "").strip()
        cat = (item.findtext("category") or "미분류").strip() or "미분류"
        pdt = _parse_pubdate((item.findtext("pubDate") or "").strip())
        if pdt:
            dates.append(pdt)
            if (now - pdt).days <= 30:
                recent_30d += 1
            if (now - pdt).days <= 7:
                recent_7d += 1
        cat_counter[cat] += 1
        if not _check_title_rules(t)["special_ok"]:
            title_special_count += 1
        if idx < 30:
            for tok in set(_extract_tokens(t)):
                kw_counter[tok] += 1

    total_rss = len(items_raw[:50])
    categories = [
        {"name": k, "count": v, "pct": round(v * 100 / total_rss)}
        for k, v in cat_counter.most_common(6)
    ] if total_rss else []
    top_cat_pct = categories[0]["pct"] if categories else 0

    avg_gap_days = None
    if len(dates) >= 2:
        ds = sorted(dates, reverse=True)
        gaps = [max(0.0, (ds[i] - ds[i + 1]).total_seconds() / 86400) for i in range(len(ds) - 1)]
        avg_gap_days = round(sum(gaps) / len(gaps), 1)

    top_keywords = [{"word": w, "count": c} for w, c in kw_counter.most_common(10)]

    c_rank_focus = min(35, round(top_cat_pct * 0.35)) if total_rss else 0
    c_rank_freq = min(35, recent_30d * 2) if recent_30d <= 18 else 35
    c_rank_clean = max(0, 30 - round((title_special_count / max(1, total_rss)) * 30))
    c_rank_score = min(100, c_rank_focus + c_rank_freq + c_rank_clean)
    overall_score = round(c_rank_score * 0.9)
    grade, percentile = _estimate_grade(overall_score)
    grade_tier, grade_name, _ = _grade_tier(overall_score)

    # 첫 페이지(20개)도 함께 내려 첫 화면에서 바로 전체 페이지 점검을 준비
    try:
        page_data = fetch_blog_posts_page(blog_id, page=1, per_page=PER_PAGE, force=force)
    except Exception:
        page_data = {
            "blog_id": blog_id,
            "page": 1,
            "per_page": PER_PAGE,
            "total_count": 0,
            "total_pages": 1,
            "posts": [],
        }

    data = {
        "blog_id": blog_id,
        "blog_title": blog_title,
        "blog_desc": blog_desc[:120],
        "total_rss": total_rss,
        "total_count": page_data["total_count"],
        "total_pages": page_data["total_pages"],
        "page": page_data["page"],
        "per_page": page_data["per_page"],
        "recent_30d": recent_30d,
        "recent_7d": recent_7d,
        "avg_gap_days": avg_gap_days,
        "top_cat_pct": top_cat_pct,
        "categories": categories,
        "top_keywords": top_keywords,
        "title_special_count": title_special_count,
        "c_rank_score": c_rank_score,
        "overall_score": overall_score,
        "grade": grade,
        "grade_tier": grade_tier,
        "grade_name": grade_name,
        "percentile": percentile,
        "posts": page_data["posts"],
    }
    _cache_set(cache_key, data)
    return data


# ---------------------------------------------------------------------------
# 노출 상태 확인 — 결과 표기는 '노출중' · '색인대기' · '미노출' 세 가지만 사용
# ---------------------------------------------------------------------------

def _check_single_index(blog_id: str, log_no: str, title: str, is_fresh: bool, search_yn: bool = True) -> dict:
    if not search_yn:
        return {
            "log_no": log_no,
            "status": "미노출",
            "rank": None,
            "note": "글 설정에서 검색 허용이 꺼져 있어요",
        }

    clean_title = re.sub(r"\s+", " ", re.sub(r"[^\w\sㄱ-ㅎㅏ-ㅣ가-힣]", " ", title)).strip()
    specials = SPECIAL_TITLE_RE.findall(title or "")

    def _search_once(q: str, ssc: str) -> tuple[bool, int | None]:
        resp = requests.get(
            "https://search.naver.com/search.naver",
            params={"ssc": ssc, "query": q},
            headers={"User-Agent": UA_DESKTOP, "Accept-Language": "ko-KR,ko;q=0.9"},
            timeout=4.5,
        )
        if resp.status_code != 200:
            return False, None
        links = []
        for b, lg in re.findall(r"https?://blog\.naver\.com/([a-zA-Z0-9_-]+)/(\d+)", resp.text):
            key = (b.lower(), lg)
            if key not in links:
                links.append(key)
        target = (blog_id.lower(), str(log_no))
        rank = next((i + 1 for i, k in enumerate(links) if k == target), None)
        if rank is not None:
            return True, rank
        if log_no and str(log_no) in resp.text and blog_id.lower() in resp.text.lower():
            return True, None
        return False, None

    try:
        found, rank = _search_once(title, "tab.blog.all")
        if found:
            return {
                "log_no": log_no,
                "status": "노출중",
                "rank": rank,
                "note": f"블로그 영역 {rank}위 노출" if rank else "검색 영역 노출 확인",
            }
        if specials and clean_title and clean_title != title.strip():
            found2, rank2 = _search_once(clean_title, "tab.blog.all")
            if found2:
                return {
                    "log_no": log_no,
                    "status": "노출중",
                    "rank": rank2,
                    "note": "특수기호 제외 시 노출 · 제목 기호 정리 권장",
                }
        found3, rank3 = _search_once(f'"{clean_title[:36]}"', "tab.nx.all")
        if found3:
            return {
                "log_no": log_no,
                "status": "노출중",
                "rank": rank3,
                "note": "통합 영역 일치 노출 확인",
            }
        if is_fresh:
            return {
                "log_no": log_no,
                "status": "색인대기",
                "rank": None,
                "note": "발행 24시간 이내 · 반영 대기 중",
            }
        return {
            "log_no": log_no,
            "status": "미노출",
            "rank": None,
            "note": "제목 특수기호·본문 마크다운·키워드 반복 점검 필요" if specials else "본문 분량·이미지·마크다운·유사문서 점검 필요",
        }
    except Exception:
        return {
            "log_no": log_no,
            "status": "색인대기",
            "rank": None,
            "note": "일시 응답 지연 · 잠시 후 다시 확인",
        }


def _check_single_index_cached(blog_id: str, log_no: str, title: str, is_fresh: bool, search_yn: bool = True) -> dict:
    sig = hashlib.md5((title or "").encode("utf-8")).hexdigest()[:10]
    key = f"chk:{blog_id}:{log_no}:{int(bool(is_fresh))}:{int(bool(search_yn))}:{sig}"
    cached = _cache_get(key, max_age_s=600)
    if cached:
        return cached
    result = _check_single_index(blog_id, log_no, title, is_fresh, search_yn)
    if "일시" not in (result.get("note") or ""):
        _cache_set(key, result)
    return result


# ---------------------------------------------------------------------------
# 개별 포스팅 본문 정밀진단
# ---------------------------------------------------------------------------

def analyze_post_content(blog_id: str, log_no: str, target_kw: str = "") -> dict:
    url = f"https://m.blog.naver.com/{urllib.parse.quote(blog_id)}/{urllib.parse.quote(str(log_no))}"
    try:
        resp = requests.get(url, headers={"User-Agent": UA_MOBILE}, timeout=7)
    except requests.RequestException:
        raise ValueError("본문을 불러오는 중 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.")
    if resp.status_code != 200:
        raise ValueError(f"포스팅 본문 조회 실패 (HTTP {resp.status_code})")

    raw_html = resp.text
    m_title = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', raw_html)
    title = html.unescape(m_title.group(1)).strip() if m_title else ""
    if " : " in title and title.endswith("블로그"):
        title = title.rsplit(" : ", 1)[0].strip()

    idx = raw_html.find("se-main-container")
    if idx != -1:
        end_idx = raw_html.find("post_footer", idx)
        if end_idx == -1:
            end_idx = raw_html.find("comment_area", idx)
        body_html = raw_html[idx : end_idx if end_idx != -1 else idx + 120000]
    else:
        body_html = raw_html

    img_count = len(re.findall(r'class="[^"]*se-image-resource[^"]*"', body_html))
    if img_count == 0:
        img_count = len(re.findall(r"postfiles\.pstatic\.net|blogfiles\.pstatic\.net", body_html))
    video_count = len(re.findall(r"se-video|se-material-video", body_html))
    quote_count = len(re.findall(r"se-quotation", body_html))
    table_count = len(re.findall(r"se-table", body_html))

    p_blocks = re.findall(r'class="se-text-paragraph[^"]*"[^>]*>([\s\S]*?)</p>', body_html)
    if p_blocks:
        lines = [_strip_tags(b) for b in p_blocks]
        lines = [ln for ln in lines if ln]
        plain = "\n".join(lines)
    else:
        plain = _strip_tags(body_html)
        lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]

    chars_with_space = len(plain)
    chars_no_space = len(re.sub(r"\s+", "", plain))
    paragraphs = len(lines)

    md_leaks = []
    for label, pat in MARKDOWN_PATTERNS:
        hits = pat.findall(plain)
        if hits:
            md_leaks.append({"label": label, "count": len(hits), "sample": hits[0][:30]})

    commercial_hits = []
    for w in COMMERCIAL_WORDS:
        c = plain.count(w)
        if c > 0:
            commercial_hits.append({"word": w, "count": c})

    tail = plain[-220:] if plain else ""
    has_cta_question = ("?" in tail) or any(k in tail for k in ("댓글", "공감", "어떠신가요", "궁금하신"))

    title_tokens = _extract_tokens(title)
    kw = (target_kw or "").strip()[:60]
    if not kw and title_tokens:
        kw = title_tokens[0]

    kw_count = plain.count(kw) if kw else 0
    kw_title_count = title.count(kw) if kw else 0
    kw_density = round((kw_count * max(1, len(kw)) * 100) / max(1, chars_no_space), 2) if kw else 0.0

    body_tokens = _extract_tokens(plain)
    top_words = [{"word": w, "count": c} for w, c in Counter(body_tokens).most_common(12)]
    bigrams = [f"{body_tokens[i]} {body_tokens[i+1]}" for i in range(len(body_tokens) - 1)]
    top_longtail = [{"phrase": p, "count": c} for p, c in Counter(bigrams).most_common(8) if c >= 2]

    t_chk = _check_title_rules(title)
    issues = []
    passed = []

    if chars_no_space >= 2000:
        len_score = 25
        passed.append(f"분량 우수 (공백 제외 {chars_no_space:,}자)")
    elif chars_no_space >= 1200:
        len_score = 16
        issues.append(f"본문 분량이 다소 짧아요 (현재 {chars_no_space:,}자 → 2,000자 이상 권장)")
    else:
        len_score = 8
        issues.append(f"본문 분량 부족 (현재 {chars_no_space:,}자 → 최소 1,500~2,000자 보강 필요)")

    if img_count >= 5:
        img_score = 20
        passed.append(f"이미지 충분 ({img_count}장)")
    elif img_count >= 2:
        img_score = 12
        issues.append(f"이미지 {img_count}장 → 5장 이상(썸네일+인포그래픽/표 이미지) 권장")
    else:
        img_score = 4
        issues.append(f"이미지 부족 ({img_count}장) → 체류시간을 위해 5장 이상 삽입 권장")

    struct_pts = 0
    if quote_count >= 3:
        struct_pts += 12
        passed.append(f"소제목·인용구 구분 양호 ({quote_count}개)")
    else:
        struct_pts += max(2, quote_count * 3)
        issues.append(f"소제목·인용구 {quote_count}개 → 최소 3개 이상(권장 5~6개)으로 나누기")
    if has_cta_question:
        struct_pts += 8
        passed.append("말미 댓글·공감 유도 질문 포함")
    else:
        issues.append("글 말미에 댓글·공감 유도 질문 1줄 추가 권장")

    title_pts = 0
    if t_chk["special_ok"]:
        title_pts += 10
        passed.append("제목 특수기호 0개 (반영 안정)")
    else:
        issues.append(f"제목 특수기호 검출 ({' '.join(t_chk['special_chars'])}) → 한글·숫자·띄어쓰기만 권장")
    if t_chk["length_ok"]:
        title_pts += 5
        passed.append(f"제목 길이 적정 ({t_chk['length']}자)")
    else:
        issues.append(f"제목 길이 {t_chk['length']}자 → 45자 이내로 압축 권장")

    kw_pts = 0
    if kw:
        if 3 <= kw_count <= 10:
            kw_pts += 10
            passed.append(f"핵심 키워드 '{kw}' 빈도 적정 ({kw_count}회, {kw_density}%)")
        elif kw_count < 3:
            kw_pts += 4
            issues.append(f"핵심 키워드 '{kw}' 부족 ({kw_count}회 → 본문 3~7회 자연 분산 권장)")
        else:
            kw_pts += 4
            issues.append(f"핵심 키워드 '{kw}' 과다 ({kw_count}회, 과다 반복 주의 → 5~8회 권장)")
    else:
        kw_pts += 5

    hyg_pts = 10
    if md_leaks:
        hyg_pts -= min(6, len(md_leaks) * 3)
        names = ", ".join(m["label"] for m in md_leaks)
        issues.append(f"마크다운 기호 노출 발견 ({names}) → 순수 텍스트 또는 표 이미지로 즉시 교체 필요")
    else:
        passed.append("마크다운 기호 노출 없음")

    if commercial_hits:
        total_comm = sum(c["count"] for c in commercial_hits)
        hyg_pts -= min(4, total_comm)
        words_str = ", ".join(f"{c['word']}({c['count']})" for c in commercial_hits[:5])
        issues.append(f"상업성 주의어 포함 ({words_str}) → 정보형 표현으로 순화 권장")
    else:
        passed.append("상업성·금칙어 미검출")

    seo_score = max(0, min(100, len_score + img_score + struct_pts + title_pts + kw_pts + hyg_pts))
    dia_score = max(0, min(100, round(len_score * 1.6 + img_score * 1.4 + struct_pts * 1.5)))
    grade, _ = _estimate_grade(seo_score)
    grade_tier, grade_name, _ = _grade_tier(seo_score)

    return {
        "blog_id": blog_id,
        "log_no": log_no,
        "title": title,
        "title_check": t_chk,
        "chars_no_space": chars_no_space,
        "chars_with_space": chars_with_space,
        "paragraphs": paragraphs,
        "img_count": img_count,
        "video_count": video_count,
        "quote_count": quote_count,
        "table_count": table_count,
        "target_kw": kw,
        "kw_count": kw_count,
        "kw_title_count": kw_title_count,
        "kw_density": kw_density,
        "has_cta_question": has_cta_question,
        "md_leaks": md_leaks,
        "commercial_hits": commercial_hits,
        "top_words": top_words,
        "top_longtail": top_longtail,
        "seo_score": seo_score,
        "dia_score": dia_score,
        "grade": grade,
        "grade_tier": grade_tier,
        "grade_name": grade_name,
        "issues": issues,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# API 엔드포인트
# ---------------------------------------------------------------------------

@app.get("/api/health")
def api_health():
    return jsonify(
        ok=True,
        service="blog-radar",
        time=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    )


@app.get("/api/blog")
def api_blog():
    if _rate_limited("blog", 60):
        return _rate_response()
    blog_id = normalize_blog_id(request.args.get("id", ""))
    if not blog_id:
        return jsonify(ok=False, error="올바른 블로그 아이디 또는 주소를 입력해 주세요."), 400
    force = request.args.get("force") == "1"
    try:
        data = fetch_blog_overview(blog_id, force=force)
        return jsonify(ok=True, data=data)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        return jsonify(ok=False, error="블로그 정보를 불러오지 못했어요. 잠시 후 다시 시도해 주세요."), 502


@app.get("/api/posts")
def api_posts():
    if _rate_limited("posts", 120):
        return _rate_response()
    blog_id = normalize_blog_id(request.args.get("id", ""))
    if not blog_id:
        return jsonify(ok=False, error="블로그 아이디가 필요합니다."), 400
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        page = 1
    page = max(1, min(page, 5000))
    try:
        data = fetch_blog_posts_page(blog_id, page=page, per_page=PER_PAGE)
        return jsonify(ok=True, data=data)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        return jsonify(ok=False, error="포스팅 목록을 불러오지 못했어요. 잠시 후 다시 시도해 주세요."), 502


@app.post("/api/check-index")
def api_check_index():
    if _rate_limited("check", 60):
        return _rate_response()
    payload = request.get_json(silent=True) or {}
    blog_id = normalize_blog_id(str(payload.get("blog_id", "")))
    items = payload.get("items") or []
    if not blog_id or not isinstance(items, list):
        return jsonify(ok=False, error="잘못된 요청입니다."), 400

    batch = items[:5]
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = {
            ex.submit(
                _check_single_index_cached,
                blog_id,
                str(it.get("log_no", ""))[:30],
                str(it.get("title", ""))[:200],
                bool(it.get("is_fresh", False)),
                bool(it.get("search_yn", True)),
            ): str(it.get("log_no", ""))[:30]
            for it in batch
            if isinstance(it, dict) and it.get("log_no") and it.get("title")
        }
        for f in concurrent.futures.as_completed(futs, timeout=9):
            lg = futs[f]
            try:
                results[lg] = f.result()
            except Exception:
                results[lg] = {
                    "log_no": lg,
                    "status": "색인대기",
                    "rank": None,
                    "note": "일시 응답 지연 · 잠시 후 다시 확인",
                }
    return jsonify(ok=True, results=results)


@app.get("/api/post")
def api_post():
    if _rate_limited("post", 60):
        return _rate_response()
    blog_id = normalize_blog_id(request.args.get("blog_id", ""))
    log_no = re.sub(r"\D", "", request.args.get("log_no", ""))[:30]
    kw = (request.args.get("kw", "") or "")[:60]
    if not blog_id or not log_no:
        return jsonify(ok=False, error="blog_id와 log_no가 필요합니다."), 400
    try:
        data = analyze_post_content(blog_id, log_no, kw)
        return jsonify(ok=True, data=data)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        return jsonify(ok=False, error="본문을 분석하지 못했어요. 잠시 후 다시 시도해 주세요."), 502


# ---------------------------------------------------------------------------
# 정적 파일 서빙 (Render · 로컬 gunicorn 용 / Vercel 은 public/ 을 직접 서빙)
# ---------------------------------------------------------------------------

@app.get("/")
def page_index():
    return send_from_directory(PUBLIC_DIR, "index.html", max_age=0)


@app.get("/about")
def page_about():
    return send_from_directory(PUBLIC_DIR, "about.html", max_age=0)


@app.get("/privacy")
def page_privacy():
    return send_from_directory(PUBLIC_DIR, "privacy.html", max_age=0)


@app.get("/terms")
def page_terms():
    return send_from_directory(PUBLIC_DIR, "terms.html", max_age=0)


@app.get("/<path:filename>")
def page_static(filename: str):
    return send_from_directory(PUBLIC_DIR, filename, max_age=3600)


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp


@app.errorhandler(404)
def _not_found(_err):
    if request.path.startswith("/api/"):
        return jsonify(ok=False, error="요청한 API 경로를 찾을 수 없습니다."), 404
    return (
        "<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>페이지를 찾을 수 없습니다 · 블로그 레이더</title></head>"
        "<body style=\"font-family:system-ui,sans-serif;background:#F3F6FB;color:#0F172A;"
        "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0\">"
        "<div style=\"text-align:center;padding:24px\"><h1 style=\"font-size:20px\">페이지를 찾을 수 없습니다</h1>"
        "<p style=\"color:#526075;font-size:14px\">주소를 다시 확인하거나 "
        "<a href=\"/\" style=\"color:#2563EB\">홈으로 돌아가기</a></p></div></body></html>",
        404,
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=True)
