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
import ipaddress
import json
import math
import os
import re
import socket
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
    s = raw.strip()
    for fmt in (
        "%a, %d %b %Y %H:%M:%S %z",
        "%a, %d %b %Y %H:%M:%S %Z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y%m%d%H%M%S",
        "%Y.%m.%d",
        "%Y-%m-%d",
    ):
        try:
            d = dt.datetime.strptime(s, fmt)
            if d.tzinfo is not None:
                d = d.astimezone(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)
            return d
        except Exception:
            continue
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is not None:
            d = d.astimezone(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)
        return d
    except Exception:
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
    cache_key = f"overview:naver:{blog_id}"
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
        "platform": "naver",
        "seo_profile": "naver",
        "platform_label": "네이버 블로그",
        "display_url": f"https://blog.naver.com/{blog_id}",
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
    # 인용구 + 소제목(SmartEditor ONE 컴포넌트·텍스트형 소제목) 통합 인식
    real_quote_count = len(re.findall(r'<div[^>]+class="[^"]*\bse-component\s+se-quotation\b[^"]*"', body_html))
    if real_quote_count == 0:
        real_quote_count = len(re.findall(r'<blockquote\b[^>]*class="[^"]*\bse-quotation-container\b[^"]*"', body_html))
    if real_quote_count == 0:
        real_quote_count = len(re.findall(r"<blockquote\b", body_html, flags=re.I))

    se_section_titles = len(re.findall(r'<div[^>]+class="[^"]*\bse-component\s+se-sectionTitle\b[^"]*"', body_html))
    html_headings = len(re.findall(r"<h[2-4]\b", body_html, flags=re.I))
    section_title_count = se_section_titles + html_headings

    # 일반 본문에서 '■ 소제목' 또는 큰 폰트(fs19/fs24/fs28) 단독 줄 소제목 보조 인식 (인용구/소제목 컴포넌트 중복 제외)
    body_without_quotes = re.sub(
        r'<div[^>]+class="[^"]*\bse-component\s+(?:se-quotation|se-sectionTitle)\b[^"]*"[\s\S]*?(?=<div[^>]+class="[^"]*\bse-component\b|$)',
        "",
        body_html,
    )
    text_heading_count = 0
    for b in re.findall(r'<p[^>]+class="[^"]*se-text-paragraph[^"]*"[^>]*>([\s\S]*?)</p>', body_without_quotes):
        t = re.sub(r"[\u200b\u200c\u200d\ufeff\xa0]", "", _strip_tags(b)).strip()
        if not t or len(t) < 2 or len(t) > 48:
            continue
        is_large = bool(re.search(r"se-fs-fs(?:19|24|28|30|32|34|38)\b", b))
        is_marker = bool(re.match(r"^(?:[■▶●◆▪▸✅💡📌]|Q\d*\.|\d+[\.\)]\s+)", t))
        if (is_large or is_marker) and not t.endswith(("다.", "요.", "음.")):
            text_heading_count += 1
    if section_title_count == 0 and text_heading_count == 0:
        plain_tmp = _strip_tags(body_without_quotes)
        for ln in plain_tmp.splitlines():
            s = ln.strip()
            if 3 <= len(s) <= 44 and re.match(r"^[■▶●◆▪▸✅💡📌]\s*\S", s) and not s.endswith(("다.", "요.")):
                text_heading_count += 1

    heading_total = section_title_count + text_heading_count
    quote_count = real_quote_count + heading_total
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
# 멀티플랫폼 지원 — 네이버 · 티스토리 · 기타 웹 블로그(RSS/Atom)
# ---------------------------------------------------------------------------

PLATFORM_LABELS = {"naver": "네이버 블로그", "tistory": "티스토리", "web": "웹 블로그"}
TISTORY_SUB_RE = re.compile(r"^[a-z0-9-]{2,40}$", re.I)
WEB_FEED_PATHS = (
    "/rss", "/rss.xml", "/feed", "/feed/", "/atom.xml",
    "/feeds/posts/default?alt=rss", "/index.xml",
)
MAX_FETCH_BYTES = 3 * 1024 * 1024
BLOCKED_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".home.arpa", ".lan")
OFFICIAL_TLDS = (
    ".go.kr", ".or.kr", ".gov", ".gov.uk", ".edu", ".ac.kr",
    ".ac.jp", ".go.jp", ".int", ".europa.eu",
)
OFFICIAL_HOSTS = (
    "law.go.kr", "gov.kr", "korea.kr", "moef.go.kr", "mohw.go.kr", "nps.or.kr",
    "nts.go.kr", "nhis.or.kr", "fsc.go.kr", "bok.or.kr", "kosis.kr", "stat.go.kr",
    "who.int", "oecd.org", "worldbank.org",
)
FRESHNESS_RE = re.compile(
    r"(?:기준일|업데이트|수정일|최종\s*수정|최종\s*업데이트|last\s+updated|updated\s*:)", re.I
)
HUMAN_WORDS = (
    "직접", "체감", "후기", "해봤", "해 보았", "경험", "솔직", "제 생각", "개인적으로",
    "실제로", "느꼈", "주의하세요", "추천드", "비교해", "판단", "꿀팁", "노하우",
    "현실", "함정", "꼭 확인", "살펴보", "생각해", "제 기준", "내 기준",
)


def _kst_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)


def _ip_is_public(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def _host_is_public(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIXES):
        return False
    try:
        return _ip_is_public(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        addr = str(info[4][0]).split("%")[0]
        try:
            if not _ip_is_public(ipaddress.ip_address(addr)):
                return False
        except ValueError:
            return False
    return True


def _validate_public_url(url: str) -> str:
    """SSRF 가드: http/https · 표준 포트(80/443) · 공인 IP/호스트만 허용."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        raise ValueError("올바른 주소를 입력해 주세요.")
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("http 또는 https 주소만 조회할 수 있습니다.")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("주소에서 도메인을 확인할 수 없습니다.")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("올바른 주소를 입력해 주세요.")
    if port is not None and port not in (80, 443):
        raise ValueError("표준 포트(80·443)의 주소만 조회할 수 있습니다.")
    if not _host_is_public(host):
        raise ValueError("내부·로컬 주소는 조회할 수 없습니다.")
    return urllib.parse.urlunsplit(parts)


def _parse_blog_input(raw: str, hint: str | None = None) -> tuple[str, str, str]:
    """입력값(주소·아이디)과 플랫폼 힌트를 (platform, identifier, display_url) 로 정리.

    platform: "naver" | "tistory" | "web" | "" (식별 실패)
    """
    s = (raw or "").strip()[:300]
    hint = (hint or "auto").strip().lower()
    if hint not in ("auto", "naver", "tistory", "web"):
        hint = "auto"
    if not s:
        return ("", "", "")

    low = s.lower()
    has_scheme = bool(re.match(r"^https?://", low))
    host_guess = ""
    if has_scheme:
        try:
            host_guess = (urllib.parse.urlsplit(s).hostname or "").lower()
        except ValueError:
            host_guess = ""
    else:
        m = re.match(r"^([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})(?::\d+)?(?:[/?#]|$)", s)
        if m:
            host_guess = m.group(1).lower()

    def _naver() -> tuple[str, str, str]:
        bid = normalize_blog_id(s)
        if not bid and hint == "naver":
            mm = re.fullmatch(r"[a-zA-Z0-9_-]{2,40}", s)
            if mm:
                bid = mm.group(0)
        if not bid:
            raise ValueError("네이버 블로그 아이디 또는 주소를 확인해 주세요.")
        return ("naver", bid, f"https://blog.naver.com/{bid}")

    def _tistory() -> tuple[str, str, str]:
        sub = ""
        if host_guess.endswith(".tistory.com"):
            sub = host_guess[: -len(".tistory.com")]
        elif not has_scheme and not host_guess and TISTORY_SUB_RE.fullmatch(s):
            sub = low
        if not sub or "." in sub or not TISTORY_SUB_RE.fullmatch(sub):
            raise ValueError("티스토리 블로그 주소(이름.tistory.com)를 확인해 주세요.")
        return ("tistory", f"{sub}.tistory.com", f"https://{sub}.tistory.com")

    def _web() -> tuple[str, str, str]:
        url = s if has_scheme else f"https://{s}"
        url = _validate_public_url(url)
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if not host or "." not in host:
            raise ValueError("웹 블로그 주소(https://...)를 확인해 주세요.")
        return ("web", host, url)

    if hint == "naver":
        return _naver()
    if hint == "tistory":
        return _tistory()
    if hint == "web":
        return _web()

    # auto
    if "naver.com" in low:
        return _naver()
    if host_guess.endswith(".tistory.com"):
        return _tistory()
    if has_scheme or host_guess:
        return _web()
    if re.fullmatch(r"[a-zA-Z0-9_-]{2,40}", s):
        return _naver()
    return ("", "", "")


def _decode_html_bytes(raw: bytes, headers=None) -> str:
    charset = ""
    if headers:
        ct = headers.get("Content-Type") or headers.get("content-type") or ""
        m = re.search(r"charset\s*=\s*[\"']?([\w.-]+)", ct, flags=re.I)
        if m:
            charset = m.group(1)
    if not charset:
        m = re.search(rb"<meta[^>]+charset\s*=\s*[\"']?([\w.-]+)", raw[:4096], flags=re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    for enc in (charset, "utf-8", "euc-kr", "cp949"):
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _safe_get(url: str, *, user_agent: str = UA_DESKTOP, timeout: float = 8.0,
              max_redirects: int = 3, max_bytes: int = MAX_FETCH_BYTES):
    """SSRF 가드(공인 호스트 · 표준 포트 · 리다이렉트 재검증)를 적용한 GET 요청."""
    current = _validate_public_url(url)
    headers = {"User-Agent": user_agent, "Accept-Language": "ko-KR,ko;q=0.9"}
    for _ in range(max_redirects + 1):
        resp = requests.get(
            current, headers=headers, timeout=timeout, allow_redirects=False, stream=True
        )
        try:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                if not loc:
                    raise ValueError("이동 경로를 확인할 수 없습니다.")
                current = _validate_public_url(urllib.parse.urljoin(current, loc))
                continue
            chunks: list[bytes] = []
            size = 0
            for chunk in resp.iter_content(65536):
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    break
                chunks.append(chunk)
            raw = b"".join(chunks)
            return resp.status_code, dict(resp.headers), _decode_html_bytes(raw, resp.headers), current
        finally:
            resp.close()
    raise ValueError("이동(리다이렉트)이 너무 많습니다.")


def _xml_local(tag: str) -> str:
    return (tag or "").split("}")[-1].lower()


def _xml_child(el, name: str, prefer_text: bool = False):
    name = name.lower()
    found = None
    for c in list(el):
        if _xml_local(c.tag) != name:
            continue
        if not prefer_text:
            return c
        if found is None:
            found = c
        if "".join(c.itertext()).strip():
            return c
    return found


def _xml_children(el, name: str) -> list:
    name = name.lower()
    return [c for c in list(el) if _xml_local(c.tag) == name]


def _xml_text(el) -> str:
    if el is None:
        return ""
    return html.unescape("".join(el.itertext())).strip()


def _parse_feed_xml(raw: str) -> dict | None:
    """RSS 2.0 / RSS 1.0(RDF) / Atom 피드를 공통 딕셔너리로 정규화."""
    cleaned = (raw or "").lstrip("\ufeff \r\n\t")
    if not cleaned:
        return None
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return None
    root_name = _xml_local(root.tag)
    items: list[dict] = []

    if root_name == "feed":  # Atom
        title = _xml_text(_xml_child(root, "title", prefer_text=True))
        desc = _xml_text(_xml_child(root, "subtitle", prefer_text=True))
        link = ""
        for lc in _xml_children(root, "link"):
            href = (lc.attrib.get("href") or "").strip()
            rel = (lc.attrib.get("rel") or "alternate").lower()
            if href and rel in ("alternate", ""):
                link = href
                break
        for e in _xml_children(root, "entry"):
            e_title = _xml_text(_xml_child(e, "title", prefer_text=True))
            e_link = ""
            for lc in _xml_children(e, "link"):
                href = (lc.attrib.get("href") or "").strip()
                rel = (lc.attrib.get("rel") or "alternate").lower()
                if href and rel in ("alternate", ""):
                    e_link = href
                    break
            e_summary = (
                _xml_text(_xml_child(e, "summary", prefer_text=True))
                or _xml_text(_xml_child(e, "content", prefer_text=True))
            )
            e_date = ""
            for dn in ("published", "updated", "issued", "modified"):
                e_date = _xml_text(_xml_child(e, dn, prefer_text=True))
                if e_date:
                    break
            cats = []
            for cc in _xml_children(e, "category"):
                term = html.unescape((cc.attrib.get("term") or _xml_text(cc)).strip()).strip()
                if term:
                    cats.append(term)
            items.append({
                "title": e_title, "link": e_link, "summary": e_summary,
                "date_raw": e_date, "categories": cats, "guid": e_link,
            })
        return {"kind": "atom", "title": title, "link": link, "description": desc, "items": items}

    channel = _xml_child(root, "channel")
    if channel is None:
        for el in root.iter():
            if _xml_local(el.tag) == "channel":
                channel = el
                break
    if channel is None:
        return None
    title = _xml_text(_xml_child(channel, "title", prefer_text=True))
    link = _xml_text(_xml_child(channel, "link", prefer_text=True))
    desc = _xml_text(_xml_child(channel, "description", prefer_text=True))
    item_els = _xml_children(channel, "item")
    if not item_els:  # RSS 1.0(RDF): <item> 이 루트 바로 아래에 올 수 있음
        item_els = _xml_children(root, "item")
    for it in item_els:
        it_title = _xml_text(_xml_child(it, "title", prefer_text=True))
        it_link = _xml_text(_xml_child(it, "link", prefer_text=True))
        guid = _xml_text(_xml_child(it, "guid", prefer_text=True))
        if not it_link and guid:
            it_link = guid
        it_desc = _xml_text(_xml_child(it, "description", prefer_text=True))
        it_date = ""
        for dn in ("pubDate", "date", "published", "updated"):
            it_date = _xml_text(_xml_child(it, dn, prefer_text=True))
            if it_date:
                break
        cats = []
        for cc in _xml_children(it, "category"):
            c = html.unescape(_xml_text(cc)).strip()
            if c:
                cats.append(c)
        items.append({
            "title": it_title, "link": it_link, "summary": it_desc,
            "date_raw": it_date, "categories": cats, "guid": guid,
        })
    return {"kind": "rss", "title": title, "link": link, "description": desc, "items": items}


def _looks_like_feed(text: str) -> bool:
    head = (text or "")[:4000].lstrip("\ufeff \r\n\t").lower()
    if not head:
        return False
    if head.startswith("<?xml"):
        return ("<rss" in head) or ("<feed" in head) or ("<rdf" in head)
    return ("<rss" in head) or ("<rdf:rdf" in head) or ("<feed " in head and "atom" in head)


def _discover_web_feed(site_url: str) -> str | None:
    """웹 블로그에서 RSS/Atom 피드 주소를 찾는다. (SSRF 가드 적용)"""
    href_candidates: list[str] = []
    page_status, page_text, page_final = 0, "", site_url
    try:
        page_status, _headers, page_text, page_final = _safe_get(site_url, timeout=7)
    except Exception:
        pass

    if page_status == 200 and page_text and _looks_like_feed(page_text):
        return page_final or site_url

    if page_status == 200 and page_text:
        for m in re.finditer(r"<link\b[^>]*>", page_text, flags=re.I):
            tag = m.group(0)
            if not re.search(r"rel\s*=\s*[\"'][^\"']*alternate", tag, flags=re.I):
                continue
            if not re.search(r"type\s*=\s*[\"']application/(?:rss|atom)\+xml", tag, flags=re.I):
                continue
            href = re.search(r"href\s*=\s*[\"']([^\"']+)[\"']", tag, flags=re.I)
            if href:
                cand = urllib.parse.urljoin(
                    page_final or site_url, html.unescape(href.group(1)).strip()
                )
                if cand not in href_candidates:
                    href_candidates.append(cand)

    parsed = urllib.parse.urlsplit(page_final or site_url)
    root = f"{parsed.scheme}://{parsed.netloc}"
    base_path = parsed.path.rstrip("/")
    path_candidates: list[str] = []
    for prefix in ([base_path] if base_path else []) + [""]:
        for p in WEB_FEED_PATHS:
            u = root + prefix + p
            if u not in path_candidates and u != site_url:
                path_candidates.append(u)

    for cand in (href_candidates + path_candidates)[:10]:
        try:
            _validate_public_url(cand)
        except ValueError:
            continue
        try:
            st, _h, body, final = _safe_get(cand, timeout=5)
        except Exception:
            continue
        if st == 200 and body and _looks_like_feed(body):
            return final or cand
    return None


def _feed_log_no(item: dict, idx: int) -> str:
    for key in ("guid", "link"):
        val = (item.get(key) or "").strip()
        if not val:
            continue
        try:
            path = urllib.parse.urlsplit(val).path if "://" in val else val
        except ValueError:
            path = val
        m = re.search(r"/(\d{1,10})/?$", path)
        if m:
            return m.group(1)
    seed = (item.get("link") or item.get("title") or f"item-{idx}").strip()
    return "rss-" + hashlib.md5(seed.encode("utf-8")).hexdigest()[:10]


def _short_date_label(pdt: dt.datetime | None) -> str:
    if not pdt:
        return ""
    secs = max(0.0, (_kst_now() - pdt).total_seconds())
    if secs < 60:
        return "방금 전"
    if secs < 3600:
        return f"{int(secs // 60)}분 전"
    if secs < 86400:
        return f"{int(secs // 3600)}시간 전"
    if secs < 86400 * 7:
        return f"{int(secs // 86400)}일 전"
    return pdt.strftime("%Y-%m-%d")


def _normalize_feed_items(feed: dict) -> list[dict]:
    now = _kst_now()
    kst = dt.timezone(dt.timedelta(hours=9))
    out: list[dict] = []
    seen: set[str] = set()
    for idx, it in enumerate(feed.get("items") or []):
        title = html.unescape(it.get("title") or "").strip() or "(제목 없음)"
        link = (it.get("link") or "").strip()
        if link.startswith("//"):
            link = "https:" + link
        cats: list[str] = []
        for c in (it.get("categories") or []):
            cc = html.unescape(c or "").strip()
            if cc and cc not in cats:
                cats.append(cc)
        category = cats[0] if cats else "미분류"
        pdt = _parse_pubdate((it.get("date_raw") or "").strip())
        log_no = _feed_log_no(it, idx)
        if log_no in seen:
            log_no = log_no + "-" + hashlib.md5((link or title).encode("utf-8")).hexdigest()[:4]
            if log_no in seen:
                log_no = f"{log_no}-{idx}"
        seen.add(log_no)
        ts = int(pdt.replace(tzinfo=kst).timestamp()) if pdt else 0
        is_fresh = bool(pdt and 0 <= (now - pdt).total_seconds() < 86400)
        t_chk = _check_title_rules(title)
        out.append({
            "log_no": log_no,
            "title": title,
            "url": link,
            "short_date": _short_date_label(pdt) or (it.get("date_raw") or "")[:20],
            "date": pdt.strftime("%Y-%m-%d %H:%M") if pdt else "",
            "ts": ts,
            "category": category,
            "tags": cats[1:],
            "is_fresh": is_fresh,
            "search_yn": True,
            "is_blocked": False,
            "is_not_open": False,
            "title_len": t_chk["length"],
            "title_specials": t_chk["special_chars"],
            "title_ok": t_chk["length_ok"] and t_chk["special_ok"],
        })
    return out


def _ts_to_kst(ts: int) -> dt.datetime | None:
    if not ts:
        return None
    try:
        d = dt.datetime.fromtimestamp(int(ts), tz=dt.timezone(dt.timedelta(hours=9)))
        return d.replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None


def _feed_overview_stats(items: list[dict]) -> dict:
    now = _kst_now()
    cat_counter: Counter[str] = Counter()
    dates: list[dt.datetime] = []
    title_special_count = 0
    recent_30d = 0
    recent_7d = 0
    kw_counter: Counter[str] = Counter()

    for idx, it in enumerate(items[:50]):
        t = it.get("title") or ""
        cat = it.get("category") or "미분류"
        pdt = _ts_to_kst(it.get("ts") or 0)
        if pdt:
            dates.append(pdt)
            age_days = max(0.0, (now - pdt).total_seconds() / 86400)
            if age_days <= 30:
                recent_30d += 1
            if age_days <= 7:
                recent_7d += 1
        cat_counter[cat] += 1
        if not _check_title_rules(t)["special_ok"]:
            title_special_count += 1
        if idx < 30:
            for tok in set(_extract_tokens(t)):
                kw_counter[tok] += 1

    total_rss = len(items[:50])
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

    return {
        "total_rss": total_rss,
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
    }


def fetch_feed_source(platform: str, blog_id: str, site_url: str = "", force: bool = False) -> dict:
    """티스토리 · 웹 블로그의 RSS/Atom 피드를 가져와 정규화한 목록까지 담아 반환."""
    cache_key = f"feed:{platform}:{blog_id}"
    if not force:
        cached = _cache_get(cache_key, max_age_s=300)
        if cached:
            return cached

    if platform == "tistory":
        sub = (blog_id or "").split(".")[0].lower()
        if not TISTORY_SUB_RE.fullmatch(sub):
            raise ValueError("티스토리 블로그 주소(이름.tistory.com)를 확인해 주세요.")
        feed_url = f"https://{sub}.tistory.com/rss"
        site_clean = f"https://{sub}.tistory.com"
        try:
            status, _headers, text, final_url = _safe_get(feed_url, timeout=7)
        except ValueError:
            raise
        except requests.RequestException:
            raise ValueError("티스토리 블로그를 찾을 수 없습니다. 주소(이름.tistory.com)를 확인해 주세요.")
        if status == 404:
            raise ValueError("티스토리 블로그를 찾을 수 없습니다. 주소(이름.tistory.com)를 확인해 주세요.")
        if status != 200:
            raise ValueError(f"티스토리 RSS 조회 실패 (HTTP {status})")
        feed_url_final = final_url or feed_url
    else:  # web
        site_clean = (site_url or "").strip()
        feed_url_final = "" if force else (_cache_get(f"feedurl:web:{blog_id}", max_age_s=60 * 60 * 24 * 7) or "")
        if not feed_url_final:
            if not site_clean:
                site_clean = f"https://{blog_id}"
            feed_url_final = _discover_web_feed(site_clean) or ""
            if not feed_url_final and site_clean.rstrip("/") != f"https://{blog_id}":
                feed_url_final = _discover_web_feed(f"https://{blog_id}") or ""
        if not feed_url_final:
            raise ValueError("이 주소에서 RSS/Atom 피드를 찾지 못했습니다. 블로그 주소나 피드 주소(/rss, /feed 등)를 확인해 주세요.")
        try:
            status, _headers, text, final_url = _safe_get(feed_url_final, timeout=7)
        except ValueError:
            raise
        except requests.RequestException:
            raise ValueError("RSS 피드를 불러오는 중 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.")
        if status != 200:
            raise ValueError(f"RSS 피드 조회 실패 (HTTP {status})")
        feed_url_final = final_url or feed_url_final

    feed = _parse_feed_xml(text)
    if not feed:
        raise ValueError("RSS/Atom 피드를 해석할 수 없습니다. 주소를 확인해 주세요.")

    out = {
        "kind": feed.get("kind") or "rss",
        "title": (feed.get("title") or blog_id or "").strip() or blog_id,
        "link": (feed.get("link") or site_clean or "").strip(),
        "description": (feed.get("description") or "")[:600],
        "feed_url": feed_url_final,
        "site_url": site_clean or f"https://{blog_id}",
        "items": _normalize_feed_items(feed),
    }
    _cache_set(cache_key, out)
    if platform == "web" and feed_url_final:
        _cache_set(f"feedurl:web:{blog_id}", feed_url_final)
    return out


def _build_feed_overview(platform: str, blog_id: str, feed: dict, site_url: str) -> dict:
    items = feed.get("items") or []
    stats = _feed_overview_stats(items)
    total = len(items)
    total_pages = max(1, math.ceil(total / PER_PAGE)) if total else 1
    return {
        "platform": platform,
        "seo_profile": "google_daum",
        "platform_label": PLATFORM_LABELS.get(platform, "웹 블로그"),
        "blog_id": blog_id,
        "display_url": site_url or feed.get("site_url") or "",
        "feed_url": feed.get("feed_url") or "",
        "blog_title": (feed.get("title") or blog_id).strip() or blog_id,
        "blog_desc": _strip_tags(feed.get("description") or "")[:120],
        "total_rss": stats["total_rss"],
        "total_count": total,
        "total_pages": total_pages,
        "pages": total_pages,
        "page": 1,
        "per_page": PER_PAGE,
        "recent_30d": stats["recent_30d"],
        "recent_7d": stats["recent_7d"],
        "avg_gap_days": stats["avg_gap_days"],
        "top_cat_pct": stats["top_cat_pct"],
        "categories": stats["categories"],
        "top_keywords": stats["top_keywords"],
        "title_special_count": stats["title_special_count"],
        "c_rank_score": stats["c_rank_score"],
        "overall_score": stats["overall_score"],
        "grade": stats["grade"],
        "grade_tier": stats["grade_tier"],
        "grade_name": stats["grade_name"],
        "percentile": stats["percentile"],
        "feed_note": "RSS/Atom 피드에 공개된 최신 글 기준으로 집계합니다.",
        "posts": items[:PER_PAGE],
    }


def fetch_tistory_overview(blog_id: str, force: bool = False) -> dict:
    cache_key = f"overview:feed:tistory:{blog_id}"
    if not force:
        cached = _cache_get(cache_key, max_age_s=300)
        if cached:
            return cached
    feed = fetch_feed_source("tistory", blog_id, force=force)
    data = _build_feed_overview("tistory", blog_id, feed, feed.get("site_url") or f"https://{blog_id}")
    _cache_set(cache_key, data)
    return data


def fetch_web_overview(blog_id: str, site_url: str, force: bool = False) -> dict:
    cache_key = f"overview:feed:web:{blog_id}"
    if not force:
        cached = _cache_get(cache_key, max_age_s=300)
        if cached:
            return cached
    feed = fetch_feed_source("web", blog_id, site_url=site_url, force=force)
    data = _build_feed_overview("web", blog_id, feed, feed.get("site_url") or site_url)
    _cache_set(cache_key, data)
    return data


def fetch_feed_posts_page(platform: str, blog_id: str, page: int = 1,
                          per_page: int = PER_PAGE, force: bool = False,
                          site_url: str = "") -> dict:
    page = max(1, int(page))
    cache_key = f"feedpage:{platform}:{blog_id}:{page}:{per_page}"
    if not force:
        cached = _cache_get(cache_key, max_age_s=180)
        if cached:
            return cached
    feed = fetch_feed_source(platform, blog_id, site_url=site_url, force=force)
    items = feed.get("items") or []
    total = len(items)
    total_pages = max(1, math.ceil(total / per_page)) if total else 1
    page = min(page, total_pages)
    start = (page - 1) * per_page
    out = {
        "platform": platform,
        "blog_id": blog_id,
        "page": page,
        "per_page": per_page,
        "total_count": total,
        "total_pages": total_pages,
        "posts": items[start:start + per_page],
    }
    _cache_set(cache_key, out)
    return out


def _lookup_feed_post_url(platform: str, blog_id: str, log_no: str) -> str:
    cached = _cache_get(f"feed:{platform}:{blog_id}", max_age_s=3600 * 6)
    if cached:
        for it in cached.get("items") or []:
            if str(it.get("log_no") or "") == str(log_no):
                return it.get("url") or ""
    return ""


# ---------------------------------------------------------------------------
# 티스토리 · 웹 블로그 — 구글·다음 SEO 100점 정밀진단
# ---------------------------------------------------------------------------

def _meta_content(html_text: str, name: str) -> str:
    target = (name or "").lower()
    for m in re.finditer(r"<meta\b[^>]*>", html_text or "", flags=re.I):
        tag = m.group(0)
        nm = re.search(r"\b(?:name|property|itemprop)\s*=\s*[\"']([^\"']+)[\"']", tag, flags=re.I)
        if not nm or nm.group(1).strip().lower() != target:
            continue
        cm = re.search(r"\bcontent\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", tag, flags=re.I | re.S)
        if cm:
            val = cm.group(1) if cm.group(1) is not None else cm.group(2)
            return html.unescape(val).strip()
    return ""


def _is_noindex(html_text: str, headers) -> bool:
    if "noindex" in _meta_content(html_text, "robots").lower():
        return True
    for k, v in (headers or {}).items():
        if str(k).lower() == "x-robots-tag" and "noindex" in str(v).lower():
            return True
    return False


def _find_tag_block(html_text: str, start_idx: int) -> str:
    m = re.match(r"<([a-zA-Z0-9]+)\b", html_text[start_idx:])
    if not m:
        return ""
    tag = m.group(1).lower()
    depth = 0
    pattern = re.compile(r"<(/?)" + re.escape(tag) + r"\b[^>]*>", flags=re.I)
    for tm in pattern.finditer(html_text, start_idx):
        if tm.group(1) == "/":
            depth -= 1
            if depth <= 0:
                return html_text[start_idx:tm.end()]
        elif not tm.group(0).rstrip().endswith("/>"):
            depth += 1
    return html_text[start_idx:start_idx + 150000]


_MAIN_CONTAINER_MARKERS = (
    r"class\s*=\s*[\"'][^\"']*(?:tt_article_useless_p_margin|contents_style|entry-content|post-content|post-body|article-content|article_body|blog-post-content|single-content|se-main-container)[^\"']*[\"']",
    r"id\s*=\s*[\"'](?:content|postContent|article|main-content|post-area)[\"']",
)


def _extract_main_html(raw_html: str) -> str:
    for pat in _MAIN_CONTAINER_MARKERS:
        for m in re.finditer(r"<([a-zA-Z0-9]+)\b[^>]*" + pat + r"[^>]*>", raw_html, flags=re.I):
            block = _find_tag_block(raw_html, m.start())
            if len(_strip_tags(block)) > 200:
                return block
    for tag in ("article", "main"):
        m = re.search(r"<" + tag + r"\b[^>]*>", raw_html, flags=re.I)
        if m:
            block = _find_tag_block(raw_html, m.start())
            if len(_strip_tags(block)) > 200:
                return block
    return raw_html


def _heading_stats(body_html: str) -> tuple[int, int, set[str]]:
    h2 = h3 = 0
    ids: set[str] = set()
    for m in re.finditer(r"<h([1-4])\b([^>]*)>([\s\S]*?)</h\1\s*>", body_html, flags=re.I):
        text = _strip_tags(m.group(3)).strip()
        if not text:
            continue
        lvl = m.group(1)
        if lvl == "2":
            h2 += 1
        elif lvl == "3":
            h3 += 1
        idm = re.search(r"\bid\s*=\s*[\"']([^\"']+)[\"']", m.group(2) or "")
        if idm:
            ids.add(idm.group(1))
    return h2, h3, ids


def _class_tokens(html_text: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r"\bclass\s*=\s*[\"']([^\"']+)[\"']", html_text, flags=re.I):
        out.extend(tok.lower() for tok in m.group(1).split())
    return out


def _toc_stats(body_html: str, heading_ids: set[str]) -> tuple[bool, int, int]:
    anchors = re.findall(r"<a\b[^>]*href\s*=\s*[\"']#([^\"']+)[\"']", body_html, flags=re.I)
    anchor_count = len(anchors)
    all_ids = set(re.findall(r"\bid\s*=\s*[\"']([^\"']+)[\"']", body_html, flags=re.I)) | heading_ids
    matched = [a for a in anchors if a in all_ids]
    has_toc_cls = any(
        tok in ("toc", "table-of-contents", "table_of_contents", "toc-area", "toc-container", "toc_wrap", "toc-wrap")
        or tok.startswith("toc-") or tok.startswith("toc_") or "목차" in tok
        for tok in _class_tokens(body_html)
    )
    toc = (len(matched) >= 2) or (has_toc_cls and anchor_count >= 1)
    return toc, anchor_count, len(matched)


def _is_official_domain(host: str) -> bool:
    h = (host or "").lower()
    if any(h == x or h.endswith("." + x) for x in OFFICIAL_HOSTS):
        return True
    return h.endswith(OFFICIAL_TLDS)


def _extract_links(body_html: str, base_url: str) -> dict:
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    internal: set[str] = set()
    external: set[str] = set()
    official: set[str] = set()
    for m in re.finditer(r"<a\b[^>]*href\s*=\s*[\"']([^\"']+)[\"']", body_html, flags=re.I):
        href = html.unescape(m.group(1)).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        try:
            abs_u = urllib.parse.urljoin(base_url, href)
            parts = urllib.parse.urlsplit(abs_u)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https"):
            continue
        h = (parts.hostname or "").lower()
        if not h:
            continue
        clean_u = abs_u.split("#")[0]
        if h == host or h == "www." + host or host == "www." + h:
            internal.add(clean_u)
        else:
            external.add(clean_u)
            if _is_official_domain(h):
                official.add(clean_u)
    return {"internal": internal, "external": external, "official": official}


def _image_stats(body_html: str) -> tuple[int, int]:
    total = 0
    with_alt = 0
    for tag in re.findall(r"<img\b[^>]*>", body_html, flags=re.I):
        wm = re.search(r"\bwidth\s*=\s*[\"']?(\d+)", tag, flags=re.I)
        hm = re.search(r"\bheight\s*=\s*[\"']?(\d+)", tag, flags=re.I)
        if (wm and int(wm.group(1)) <= 2) or (hm and int(hm.group(1)) <= 2):
            continue
        total += 1
        alt = ""
        am = re.search(r"\balt\s*=\s*\"([^\"]*)\"", tag, flags=re.I | re.S)
        if am:
            alt = html.unescape(am.group(1)).strip()
        else:
            am2 = re.search(r"\balt\s*=\s*'([^']*)'", tag, flags=re.I | re.S)
            if am2:
                alt = html.unescape(am2.group(1)).strip()
            else:
                am3 = re.search(r"\balt\s*=\s*([^\s>]+)", tag, flags=re.I)
                if am3:
                    alt = am3.group(1).strip("\"'")
        if alt:
            with_alt += 1
    return total, with_alt


def _jsonld_types(html_text: str) -> list[str]:
    types: list[str] = []

    def walk(node, depth: int = 0):
        if depth > 12:
            return
        if isinstance(node, dict):
            t = node.get("@type")
            if isinstance(t, str):
                types.append(t)
            elif isinstance(t, list):
                for x in t:
                    if isinstance(x, str):
                        types.append(x)
            for v in node.values():
                if isinstance(v, (dict, list)):
                    walk(v, depth + 1)
        elif isinstance(node, list):
            for x in node:
                walk(x, depth + 1)

    for m in re.finditer(
        r"<script\b[^>]*type\s*=\s*[\"']application/ld\+json[\"'][^>]*>([\s\S]*?)</script>",
        html_text or "", flags=re.I,
    ):
        blob = m.group(1).strip()
        if not blob:
            continue
        try:
            walk(json.loads(blob))
        except Exception:
            types.extend(re.findall(r"\"@type\"\s*:\s*\"([^\"]+)\"", blob))
    seen: list[str] = []
    for t in types:
        if t and t not in seen:
            seen.append(t)
    return seen


def _extract_published_ts(html_text: str) -> int:
    cands: list[str] = []
    for prop in ("article:published_time", "og:regDate", "article:modified_time"):
        v = _meta_content(html_text, prop)
        if v:
            cands.append(v)
    m = re.search(r"\"datePublished\"\s*:\s*\"([^\"]+)\"", html_text or "")
    if m:
        cands.append(m.group(1))
    for m in re.finditer(r"<time[^>]+datetime\s*=\s*[\"']([^\"']+)[\"']", html_text or "", flags=re.I):
        cands.append(m.group(1))
        if len(cands) > 6:
            break
    for c in cands:
        pdt = _parse_pubdate(c)
        if pdt:
            return int(pdt.replace(tzinfo=dt.timezone(dt.timedelta(hours=9))).timestamp())
    return 0


def _search_public_for_url(title: str, url: str) -> bool:
    """공개 검색(네이버 블로그 영역)에서 글 주소가 보이는지 간단히 확인."""
    clean = re.sub(r"\s+", " ", re.sub(r"[^\w\sㄱ-ㅎㅏ-ㅣ가-힣]", " ", title or "")).strip()
    q = clean[:60] or (title or "")[:60]
    if not q:
        return False
    try:
        resp = requests.get(
            "https://search.naver.com/search.naver",
            params={"ssc": "tab.blog.all", "query": q},
            headers={"User-Agent": UA_DESKTOP, "Accept-Language": "ko-KR,ko;q=0.9"},
            timeout=4.5,
        )
    except requests.RequestException:
        return False
    if resp.status_code != 200:
        return False
    target_host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not target_host:
        return False
    return target_host in resp.text.lower()


def _analyze_google_daum_seo(raw_html: str, headers: dict, post_url: str, blog_id: str,
                             log_no: str, platform: str, target_kw: str = "") -> dict:
    host = (urllib.parse.urlsplit(post_url).hostname or blog_id or "").lower()

    # 제목 · 메타
    title = _meta_content(raw_html, "og:title")
    if not title:
        mt = re.search(r"<title[^>]*>([\s\S]*?)</title>", raw_html, flags=re.I)
        title = html.unescape(_strip_tags(mt.group(1))).strip() if mt else ""
    if not title:
        mt2 = re.search(r"<h1[^>]*>([\s\S]*?)</h1>", raw_html, flags=re.I)
        if mt2:
            title = html.unescape(_strip_tags(mt2.group(1))).strip()
    if " | " in title and len(title) > 30:
        title = title.split(" | ")[0].strip()
    t_chk = _check_title_rules(title)

    meta_desc = _meta_content(raw_html, "description") or _meta_content(raw_html, "og:description")
    meta_desc_len = len(meta_desc)
    robots_noindex = _is_noindex(raw_html, headers)
    jsonld_types = _jsonld_types(raw_html)
    lower_types = [t.lower() for t in jsonld_types]
    has_faq = "faqpage" in lower_types
    has_article = any(t in ("article", "blogposting", "newsarticle", "posting") for t in lower_types)

    # 본문 영역 추출
    body_html = _extract_main_html(raw_html)
    cleaned_html = re.sub(
        r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<noscript[\s\S]*?</noscript>",
        " ", body_html, flags=re.I,
    )
    plain = _strip_tags(cleaned_html)
    chars_with_space = len(plain)
    chars_no_space = len(re.sub(r"\s+", "", plain))
    paragraphs = len([ln for ln in plain.splitlines() if ln.strip()])

    h2, h3, heading_ids = _heading_stats(body_html)
    heading_count = h2 + h3
    table_count = len(re.findall(r"<table\b", body_html, flags=re.I))
    toc, toc_anchors, toc_matched = _toc_stats(body_html, heading_ids)
    links = _extract_links(body_html, post_url)
    internal_cnt = len(links["internal"])
    external_cnt = len(links["external"])
    official_cnt = len(links["official"])
    img_total, img_alt = _image_stats(body_html)
    img_alt_rate = round(img_alt * 100 / img_total) if img_total else 0
    freshness_signal = bool(FRESHNESS_RE.search(plain))
    human_hits = [w for w in HUMAN_WORDS if w in plain]
    human_count = len(human_hits)

    # 핵심 키워드
    title_tokens = _extract_tokens(title)
    raw_kw = (target_kw or "").strip()[:60]
    kw_auto = not bool(raw_kw)
    kw = raw_kw or (title_tokens[0] if title_tokens else "")
    kw_pos = title.find(kw) if kw else -1
    kw_title_count = title.count(kw) if kw else 0
    kw_body_count = plain.count(kw) if kw else 0
    front_limit = max(10, int(len(title) * 0.45))
    kw_front_ok = bool(kw and 0 <= kw_pos <= front_limit)

    checks: list[dict] = []

    def add_check(cid: str, cat_key: str, cat_name: str, label: str, ok: bool,
                  score: int, max_score: int, detail: str, fix: str) -> None:
        checks.append({
            "id": cid,
            "category_key": cat_key,
            "category": cat_name,
            "label": label,
            "ok": bool(ok),
            "score": int(score),
            "max": int(max_score),
            "detail": detail,
            "fix": "" if ok else fix,
        })

    # 색인 차단(감점 아님 · 경고)
    checks.append({
        "id": "robots_noindex",
        "category_key": "index",
        "category": "색인",
        "label": "meta robots noindex 없음",
        "ok": not robots_noindex,
        "score": 0,
        "max": 0,
        "detail": "meta robots noindex 감지 · 검색 노출이 차단되어 있어요" if robots_noindex else "meta robots noindex 없음 (색인 가능)",
        "fix": "meta robots의 noindex를 제거해 주세요." if robots_noindex else "",
    })

    # 1) 제목 (10점)
    t_len = len(title)
    if 12 <= t_len <= 45:
        tl_score, tl_ok = 6, True
        tl_detail = f"제목 {t_len}자 (권장 12~45자)"
        tl_fix = ""
    elif 1 <= t_len and (8 <= t_len < 12 or 45 < t_len <= 55):
        tl_score, tl_ok = 3, False
        tl_detail = f"제목 {t_len}자 (권장 12~45자 범위에서 벗어남)"
        tl_fix = "제목을 12~45자 안쪽으로 다듬어 주세요."
    else:
        tl_score, tl_ok = 0, False
        tl_detail = f"제목 {t_len}자 (권장 12~45자)"
        tl_fix = "제목을 12~45자로 작성해 주세요."
    add_check("title_len", "title", "제목", "제목 길이 12~45자", tl_ok, tl_score, 6, tl_detail, tl_fix)

    if not kw:
        tkw_score, tkw_ok = 0, False
        tkw_detail = "핵심 키워드를 확인할 수 없음"
        tkw_fix = "제목에 핵심 키워드를 담아 주세요."
    elif kw_pos < 0:
        tkw_score, tkw_ok = 0, False
        tkw_detail = f"핵심 키워드 '{kw}'가 제목에 없음"
        tkw_fix = f"핵심 키워드 '{kw}'를 제목 앞쪽에 배치해 주세요."
    elif kw_front_ok:
        tkw_score, tkw_ok = 4, True
        tkw_detail = f"핵심 키워드 '{kw}' 제목 앞부분({kw_pos + 1}번째 글자) 배치"
        tkw_fix = ""
    else:
        tkw_score, tkw_ok = 2, False
        tkw_detail = f"핵심 키워드 '{kw}' 제목 뒤쪽({kw_pos + 1}번째 글자) 배치"
        tkw_fix = f"핵심 키워드 '{kw}'를 제목 앞쪽(앞 45% 이내)으로 옮겨 주세요."
    add_check("title_kw_front", "title", "제목", "핵심 키워드 앞배치", tkw_ok, tkw_score, 4, tkw_detail, tkw_fix)

    # 2) 분량 (20점)
    n = chars_no_space
    if 2500 <= n <= 5000:
        bl_score, bl_ok = 20, True
        bl_detail = f"본문 공백 제외 {n:,}자 (권장 2,500~5,000자 충족)"
        bl_fix = ""
    elif 2000 <= n < 2500:
        bl_score, bl_ok = 17, True
        bl_detail = f"본문 공백 제외 {n:,}자 (2,000자 이상 충족 · 2,500자 이상 권장)"
        bl_fix = ""
    elif 5000 < n <= 8000:
        bl_score, bl_ok = 17, True
        bl_detail = f"본문 공백 제외 {n:,}자 (권장 5,000자 초과)"
        bl_fix = ""
    elif n > 8000:
        bl_score, bl_ok = 13, False
        bl_detail = f"본문 공백 제외 {n:,}자 (너무 김 · 권장 2,500~5,000자)"
        bl_fix = "핵심 위주로 덜어내 5,000자 안쪽으로 정리해 주세요."
    elif 1500 <= n < 2000:
        bl_score, bl_ok = 12, False
        bl_detail = f"본문 공백 제외 {n:,}자 (2,000자 미만)"
        bl_fix = "본문을 2,000자 이상(권장 2,500~5,000자)으로 보강해 주세요."
    elif 1000 <= n < 1500:
        bl_score, bl_ok = 7, False
        bl_detail = f"본문 공백 제외 {n:,}자 (2,000자 미만)"
        bl_fix = "본문을 2,000자 이상(권장 2,500~5,000자)으로 보강해 주세요."
    elif 500 <= n < 1000:
        bl_score, bl_ok = 3, False
        bl_detail = f"본문 공백 제외 {n:,}자 (2,000자 미만)"
        bl_fix = "본문을 2,000자 이상(권장 2,500~5,000자)으로 보강해 주세요."
    else:
        bl_score, bl_ok = 0, False
        bl_detail = f"본문 공백 제외 {n:,}자 (2,000자 미만)"
        bl_fix = "본문을 2,000자 이상(권장 2,500~5,000자)으로 보강해 주세요."
    add_check("body_len", "body", "분량", "본문 2,000자 이상 (권장 2,500~5,000자)", bl_ok, bl_score, 20, bl_detail, bl_fix)

    # 3) 문서 구조 (20점)
    if heading_count >= 4:
        hd_score, hd_ok = 8, True
        hd_detail = f"H2/H3 소제목 {heading_count}개 (H2 {h2} · H3 {h3}, 권장 4개 이상)"
        hd_fix = ""
    elif heading_count >= 2:
        hd_score, hd_ok = 5, False
        hd_detail = f"H2/H3 소제목 {heading_count}개 (H2 {h2} · H3 {h3}, 권장 4개 이상)"
        hd_fix = "H2/H3 소제목을 4개 이상으로 나눠 주세요."
    elif heading_count == 1:
        hd_score, hd_ok = 3, False
        hd_detail = f"H2/H3 소제목 1개 (H2 {h2} · H3 {h3}, 권장 4개 이상)"
        hd_fix = "H2/H3 소제목을 4개 이상으로 나눠 주세요."
    else:
        hd_score, hd_ok = 0, False
        hd_detail = "H2/H3 소제목 없음 (권장 4개 이상)"
        hd_fix = "H2/H3 소제목을 4개 이상으로 나눠 주세요."
    add_check("headings", "structure", "문서 구조", "H2/H3 소제목 4개 이상", hd_ok, hd_score, 8, hd_detail, hd_fix)

    add_check(
        "table", "structure", "문서 구조", "표(table) 1개 이상",
        table_count >= 1, 6 if table_count >= 1 else 0, 6,
        f"HTML 표(table) {table_count}개" if table_count >= 1 else "HTML 표(table) 없음",
        "핵심 비교·수치 정보를 표(table) 1개 이상으로 정리해 주세요.",
    )

    add_check(
        "toc", "structure", "문서 구조", "클릭형 목차(TOC) 앵커 링크",
        toc, 6 if toc else 0, 6,
        f"목차 앵커 링크 확인 (앵커 {toc_anchors}개 · 제목 연결 {toc_matched}개)" if toc else f"목차 앵커 링크 없음 (앵커 {toc_anchors}개)",
        "글 상단에 제목으로 이동하는 클릭형 목차(앵커 링크)를 넣어 주세요.",
    )

    # 4) 링크·신뢰 (15점)
    if internal_cnt >= 3:
        il_score, il_ok = 8, True
    elif internal_cnt >= 1:
        il_score, il_ok = 4, False
    else:
        il_score, il_ok = 0, False
    add_check(
        "internal_links", "links", "링크·신뢰", "같은 도메인 내부링크 3개 이상",
        il_ok, il_score, 8,
        f"같은 도메인 내부링크 {internal_cnt}개 (권장 3개 이상)" if internal_cnt else "같은 도메인 내부링크 없음 (권장 3개 이상)",
        "관련 글 3개 이상으로 내부링크를 연결해 주세요.",
    )

    if official_cnt >= 1:
        el_score, el_ok = 7, True
        el_detail = f"외부 공식 출처 {official_cnt}개 (외부 링크 총 {external_cnt}개)"
    elif external_cnt >= 1:
        el_score, el_ok = 4, False
        el_detail = f"외부 링크 {external_cnt}개 (공식 출처 없음)"
    else:
        el_score, el_ok = 0, False
        el_detail = "외부 출처 링크 없음"
    add_check(
        "external_links", "links", "링크·신뢰", "외부 공식 출처 링크",
        el_ok, el_score, 7, el_detail,
        "정부·공공기관 등 공식 출처 링크를 1개 이상 걸어 주세요.",
    )

    # 5) 이미지·메타 (15점)
    if 120 <= meta_desc_len <= 155:
        md_score, md_ok = 6, True
        md_detail = f"meta description {meta_desc_len}자 (권장 120~155자)"
        md_fix = ""
    elif 80 <= meta_desc_len < 120 or 155 < meta_desc_len <= 200:
        md_score, md_ok = 4, False
        md_detail = f"meta description {meta_desc_len}자 (권장 120~155자)"
        md_fix = "meta description을 120~155자로 다듬어 주세요."
    elif meta_desc_len > 0:
        md_score, md_ok = 2, False
        md_detail = f"meta description {meta_desc_len}자 (권장 120~155자)"
        md_fix = "meta description을 120~155자로 다듬어 주세요."
    else:
        md_score, md_ok = 0, False
        md_detail = "meta description 없음 (권장 120~155자)"
        md_fix = "meta description을 120~155자로 채워 검색 결과 설명을 다듬어 주세요."
    add_check("meta_description", "image_meta", "이미지·메타", "meta description 120~155자",
              md_ok, md_score, 6, md_detail, md_fix)

    if img_total >= 3:
        im_score, im_ok = 5, True
        im_detail = f"이미지 {img_total}장 (권장 3장 이상)"
        im_fix = ""
    elif img_total >= 1:
        im_score, im_ok = 3, False
        im_detail = f"이미지 {img_total}장 (권장 3장 이상)"
        im_fix = "본문 이해를 돕는 이미지를 3장 이상 넣어 주세요."
    else:
        im_score, im_ok = 0, False
        im_detail = "이미지 없음 (권장 3장 이상)"
        im_fix = "본문 이해를 돕는 이미지를 3장 이상 넣어 주세요."
    add_check("images", "image_meta", "이미지·메타", "이미지 3장 이상", im_ok, im_score, 5, im_detail, im_fix)

    if img_total == 0:
        al_score, al_ok = 0, False
        al_detail = "이미지 없음 · alt 채움률 확인 불가"
        al_fix = "이미지를 넣고 모든 이미지에 alt(대체 텍스트)를 채워 주세요."
    elif img_alt_rate >= 80:
        al_score, al_ok = 4, True
        al_detail = f"이미지 alt 채움률 {img_alt_rate}% ({img_alt}/{img_total})"
        al_fix = ""
    elif img_alt_rate >= 50:
        al_score, al_ok = 2, False
        al_detail = f"이미지 alt 채움률 {img_alt_rate}% ({img_alt}/{img_total})"
        al_fix = "모든 이미지에 alt(대체 텍스트)를 채워 주세요."
    else:
        al_score, al_ok = (1 if img_alt > 0 else 0), False
        al_detail = f"이미지 alt 채움률 {img_alt_rate}% ({img_alt}/{img_total})"
        al_fix = "모든 이미지에 alt(대체 텍스트)를 채워 주세요."
    add_check("img_alt", "image_meta", "이미지·메타", "이미지 alt 채움률 80% 이상",
              al_ok, al_score, 4, al_detail, al_fix)

    # 6) 리치 스니펫·최신성 (20점)
    type_str = ", ".join(jsonld_types[:4])
    if has_faq:
        js_score, js_ok = 8, True
        js_detail = f"FAQPage JSON-LD 있음 ({type_str})" if type_str else "FAQPage JSON-LD 있음"
        js_fix = ""
    elif has_article:
        js_score, js_ok = 5, False
        js_detail = f"Article 계열 JSON-LD 있음 ({type_str}) · FAQPage 없음"
        js_fix = "자주 묻는 질문(FAQ)을 만들고 FAQPage JSON-LD 구조화 데이터를 추가해 주세요."
    else:
        js_score, js_ok = 0, False
        js_detail = "JSON-LD 구조화 데이터 없음"
        js_fix = "자주 묻는 질문(FAQ)을 만들고 FAQPage JSON-LD 구조화 데이터를 추가해 주세요."
    add_check("jsonld", "rich", "리치 스니펫·최신성", "FAQPage JSON-LD (또는 Article)",
              js_ok, js_score, 8, js_detail, js_fix)

    add_check(
        "freshness", "rich", "리치 스니펫·최신성", "기준일·업데이트·수정일 최신성 신호",
        freshness_signal, 6 if freshness_signal else 0, 6,
        "본문에서 최신성 신호(기준일·업데이트·수정일) 확인" if freshness_signal else "본문에 기준일·업데이트·수정일 표기 없음",
        "본문에 '기준일'이나 '최종 수정일' 등 날짜 기준을 표기해 주세요.",
    )

    if human_count >= 3:
        hm_score, hm_ok = 6, True
    elif human_count >= 1:
        hm_score, hm_ok = 3, False
    else:
        hm_score, hm_ok = 0, False
    hm_detail = f"사람 관점·실전 판단 표현 {human_count}종 감지"
    if human_hits:
        hm_detail += f" ({', '.join(human_hits[:5])})"
    add_check("human_perspective", "rich", "리치 스니펫·최신성", "사람 관점·실전 판단 표현",
              hm_ok, hm_score, 6, hm_detail,
              "직접 경험·실전 판단이 드러나는 문장(예: '직접 써보니', '제 기준으로는')을 2~3곳 넣어 주세요.")

    cat_meta = [
        ("title", "제목", 10),
        ("body", "분량", 20),
        ("structure", "문서 구조", 20),
        ("links", "링크·신뢰", 15),
        ("image_meta", "이미지·메타", 15),
        ("rich", "리치 스니펫·최신성", 20),
    ]
    categories = []
    for key, name, mx in cat_meta:
        sc = min(mx, sum(c["score"] for c in checks if c["category_key"] == key))
        categories.append({"key": key, "name": name, "score": sc, "max": mx, "pct": round(sc * 100 / mx) if mx else 0})

    total_score = max(0, min(100, sum(c["score"] for c in categories)))
    fixes: list[str] = []
    for c in checks:
        if not c["ok"] and c.get("fix") and c["fix"] not in fixes:
            fixes.append(c["fix"])
    passed = [f"{c['label']} — {c['detail']}" for c in checks if c["ok"] and c["max"] > 0]

    grade, percentile = _estimate_grade(total_score)
    grade_tier, grade_name, _ = _grade_tier(total_score)

    return {
        "platform": platform,
        "seo_profile": "google_daum",
        "blog_id": blog_id,
        "log_no": log_no,
        "url": post_url,
        "site_host": host,
        "title": title,
        "title_check": t_chk,
        "target_kw": kw,
        "kw_auto": kw_auto,
        "kw_title_count": kw_title_count,
        "kw_body_count": kw_body_count,
        "kw_pos": kw_pos,
        "chars_no_space": chars_no_space,
        "chars_with_space": chars_with_space,
        "paragraphs": paragraphs,
        "h2_count": h2,
        "h3_count": h3,
        "heading_count": heading_count,
        "table_count": table_count,
        "toc": toc,
        "toc_anchor_count": toc_anchors,
        "internal_link_count": internal_cnt,
        "external_link_count": external_cnt,
        "official_link_count": official_cnt,
        "img_count": img_total,
        "img_alt_count": img_alt,
        "img_alt_rate": img_alt_rate,
        "meta_description": meta_desc[:320],
        "meta_desc_len": meta_desc_len,
        "has_faq_jsonld": has_faq,
        "has_article_jsonld": has_article,
        "jsonld_types": jsonld_types,
        "freshness_signal": freshness_signal,
        "human_signal_count": human_count,
        "human_signals": human_hits[:8],
        "robots_noindex": robots_noindex,
        "total_score": total_score,
        "seo_score": total_score,
        "grade": grade,
        "grade_tier": grade_tier,
        "grade_name": grade_name,
        "percentile": percentile,
        "categories": categories,
        "checks": checks,
        "fixes": fixes,
        "issues": fixes,
        "passed": passed,
    }


def analyze_feed_post(platform: str, blog_id: str, log_no: str, post_url: str = "",
                      target_kw: str = "") -> dict:
    url = (post_url or "").strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if not url:
        if platform == "tistory" and log_no:
            url = f"https://{blog_id}/{urllib.parse.quote(str(log_no))}"
        else:
            url = _lookup_feed_post_url(platform, blog_id, log_no)
    if not url:
        raise ValueError("글 주소(url)가 필요합니다. 목록에서 글을 다시 선택해 주세요.")
    if not log_no:
        try:
            path = urllib.parse.urlsplit(url).path
        except ValueError:
            path = ""
        m = re.search(r"/(\d{1,10})/?$", path)
        log_no = m.group(1) if m else ("rss-" + hashlib.md5(url.encode("utf-8")).hexdigest()[:10])
    try:
        status, headers, raw_html, final_url = _safe_get(url, user_agent=UA_DESKTOP, timeout=8)
    except ValueError:
        raise
    except requests.RequestException:
        raise ValueError("본문을 불러오는 중 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.")
    if status != 200:
        raise ValueError(f"포스팅 본문 조회 실패 (HTTP {status})")
    return _analyze_google_daum_seo(raw_html, headers, final_url or url, blog_id, log_no, platform, target_kw)


def _check_single_index_feed(platform: str, blog_id: str, log_no: str, title: str,
                             url: str = "", is_fresh: bool = False, ts: int = 0) -> dict:
    """티스토리 · 웹 블로그 글의 노출 상태 — 노출중 / 색인대기 / 미노출 세 가지만 반환."""
    post_url = (url or "").strip()
    if not post_url:
        if platform == "tistory" and log_no:
            post_url = f"https://{blog_id}/{urllib.parse.quote(str(log_no))}"
        else:
            post_url = _lookup_feed_post_url(platform, blog_id, log_no)
    if not post_url:
        return {"log_no": log_no, "status": "색인대기", "rank": None, "note": "글 주소 확인 필요 · 다시 조회 후 검사"}
    try:
        status, headers, text, final_url = _safe_get(post_url, timeout=6)
    except ValueError:
        return {"log_no": log_no, "status": "미노출", "rank": None, "note": "주소를 확인할 수 없어요"}
    except requests.RequestException:
        return {"log_no": log_no, "status": "색인대기", "rank": None, "note": "일시 응답 지연 · 잠시 후 다시 확인"}
    if status in (404, 410):
        return {"log_no": log_no, "status": "미노출", "rank": None, "note": f"페이지 없음 (HTTP {status})"}
    if status != 200:
        return {"log_no": log_no, "status": "색인대기", "rank": None, "note": f"일시 응답 지연 (HTTP {status})"}
    if _is_noindex(text, headers):
        return {"log_no": log_no, "status": "미노출", "rank": None, "note": "noindex 설정 · 검색 노출 제한"}
    published = _extract_published_ts(text) or int(ts or 0)
    now_ts = int(time.time())
    if published and 0 < now_ts - published < 3 * 86400:
        return {"log_no": log_no, "status": "색인대기", "rank": None, "note": "발행 3일 이내 · 색인 반영 대기 중"}
    if is_fresh and not published:
        return {"log_no": log_no, "status": "색인대기", "rank": None, "note": "발행 3일 이내 · 색인 반영 대기 중"}
    if _search_public_for_url(title, final_url or post_url):
        return {"log_no": log_no, "status": "노출중", "rank": None, "note": "검색 영역 노출 확인"}
    return {"log_no": log_no, "status": "노출중", "rank": None, "note": "크롤링 가능 · 검색 확인"}


def _check_single_index_feed_cached(platform: str, blog_id: str, log_no: str, title: str,
                                    url: str, is_fresh: bool, ts: int) -> dict:
    sig = hashlib.md5((title or "").encode("utf-8")).hexdigest()[:10]
    key = f"chk:{platform}:{blog_id}:{log_no}:{int(bool(is_fresh))}:{int(ts or 0)}:{sig}"
    cached = _cache_get(key, max_age_s=600)
    if cached:
        return cached
    result = _check_single_index_feed(platform, blog_id, log_no, title, url, is_fresh, ts)
    if "일시" not in (result.get("note") or ""):
        _cache_set(key, result)
    return result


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
    hint = (request.args.get("platform") or "auto").strip().lower()
    try:
        platform, blog_id, display_url = _parse_blog_input(request.args.get("id", ""), hint)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if not platform or not blog_id:
        return jsonify(ok=False, error="올바른 블로그 아이디 또는 주소를 입력해 주세요."), 400
    force = request.args.get("force") == "1"
    try:
        if platform == "naver":
            data = fetch_blog_overview(blog_id, force=force)
        elif platform == "tistory":
            data = fetch_tistory_overview(blog_id, force=force)
        else:
            data = fetch_web_overview(blog_id, display_url, force=force)
        data["platform"] = platform
        data["seo_profile"] = "naver" if platform == "naver" else "google_daum"
        data.setdefault("platform_label", PLATFORM_LABELS.get(platform, "블로그"))
        return jsonify(ok=True, data=data)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        return jsonify(ok=False, error="블로그 정보를 불러오지 못했어요. 잠시 후 다시 시도해 주세요."), 502


@app.get("/api/posts")
def api_posts():
    if _rate_limited("posts", 120):
        return _rate_response()
    hint = (request.args.get("platform") or "auto").strip().lower()
    try:
        platform, blog_id, display_url = _parse_blog_input(request.args.get("id", ""), hint)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if not platform or not blog_id:
        return jsonify(ok=False, error="블로그 아이디가 필요합니다."), 400
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        page = 1
    page = max(1, min(page, 5000))
    site_url = (request.args.get("site") or "").strip()[:300] or display_url
    try:
        if platform == "naver":
            data = fetch_blog_posts_page(blog_id, page=page, per_page=PER_PAGE)
        else:
            data = fetch_feed_posts_page(platform, blog_id, page=page, per_page=PER_PAGE, site_url=site_url)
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
    platform_hint = str(payload.get("platform") or "naver").strip().lower()
    if platform_hint not in ("naver", "tistory", "web", "auto"):
        platform_hint = "auto"
    items = payload.get("items") or []
    if not isinstance(items, list):
        return jsonify(ok=False, error="잘못된 요청입니다."), 400
    try:
        platform, blog_id, _disp = _parse_blog_input(str(payload.get("blog_id", "")), platform_hint)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if not platform or not blog_id:
        return jsonify(ok=False, error="잘못된 요청입니다."), 400

    batch = items[:5]
    results = {}

    if platform == "naver":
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
            try:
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
            except concurrent.futures.TimeoutError:
                for lg in futs.values():
                    results.setdefault(lg, {
                        "log_no": lg,
                        "status": "색인대기",
                        "rank": None,
                        "note": "일시 응답 지연 · 잠시 후 다시 확인",
                    })
        return jsonify(ok=True, results=results)

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = {}
        for it in batch:
            if not isinstance(it, dict) or not it.get("log_no"):
                continue
            lg = str(it.get("log_no", ""))[:40]
            try:
                ts_val = int(it.get("ts") or 0)
            except (TypeError, ValueError):
                ts_val = 0
            futs[ex.submit(
                _check_single_index_feed_cached,
                platform,
                blog_id,
                lg,
                str(it.get("title", ""))[:200],
                str(it.get("url", ""))[:500],
                bool(it.get("is_fresh", False)),
                ts_val,
            )] = lg
        try:
            for f in concurrent.futures.as_completed(futs, timeout=14):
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
        except concurrent.futures.TimeoutError:
            pass
    for it in batch:
        if isinstance(it, dict) and it.get("log_no"):
            lg = str(it.get("log_no", ""))[:40]
            results.setdefault(lg, {
                "log_no": lg,
                "status": "색인대기",
                "rank": None,
                "note": "일시 응답 지연 · 잠시 후 다시 확인",
            })
    return jsonify(ok=True, results=results)


@app.get("/api/post")
def api_post():
    if _rate_limited("post", 60):
        return _rate_response()
    hint = (request.args.get("platform") or "auto").strip().lower()
    raw_blog = request.args.get("blog_id", "")
    post_url = (request.args.get("url") or "").strip()[:500]
    kw = (request.args.get("kw", "") or "")[:60]
    try:
        platform, blog_id, _disp = _parse_blog_input(raw_blog, hint)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if not platform or not blog_id:
        return jsonify(ok=False, error="blog_id가 필요합니다."), 400

    if platform == "naver":
        log_no = re.sub(r"\D", "", request.args.get("log_no", ""))[:30]
        if not log_no:
            return jsonify(ok=False, error="blog_id와 log_no가 필요합니다."), 400
        try:
            data = analyze_post_content(blog_id, log_no, kw)
            data["platform"] = "naver"
            data["seo_profile"] = "naver"
            return jsonify(ok=True, data=data)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        except Exception:
            return jsonify(ok=False, error="본문을 분석하지 못했어요. 잠시 후 다시 시도해 주세요."), 502

    log_no = re.sub(r"[^\w.-]", "", str(request.args.get("log_no", "")))[:40]
    if not log_no and not post_url:
        return jsonify(ok=False, error="log_no 또는 url이 필요합니다."), 400
    try:
        data = analyze_feed_post(platform, blog_id, log_no, post_url, kw)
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
