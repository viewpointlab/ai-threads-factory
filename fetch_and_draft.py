#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""해외 AI 사례 → 스레드(Threads) 복붙 초안 자동 공장.

흐름
  1) 수집  : Hacker News (Algolia API) 최근 48시간 인기 글 + RSS(Atom/RSS)
  2) 선별  : AI 활용·워크플로·프롬프트·자동화 관련도 점수 → 후보 10건
  3) 각색  : Gemini 무료 API에 프롬프트(prompts/threads_ko.md)와 후보를 보내 한국어 초안 생성
  4) 저장  : drafts/YYYY-MM-DD.md · state/seen.json · GitHub Actions Summary · GitHub Issue
             (자동 게시는 절대 하지 않는다 — 사람이 복붙해서 수동 게시)
  5) 절대 규칙: 날짜·출처 URL이 없거나 발췌로 확인할 수 없는 후보는 버린다. 없는 숫자·사실 금지.

의존성: 파이썬 표준 라이브러리만 사용 (pip install 없음).
환경변수: GEMINI_API_KEY (필수) · GITHUB_TOKEN · GITHUB_REPOSITORY · GITHUB_STEP_SUMMARY (Actions에서 자동)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
KST = ZoneInfo("Asia/Seoul")
UA = "ai-threads-factory/1.0 (+https://github.com/viewpointlab/ai-threads-factory)"
HN_SEARCH = "https://hn.algolia.com/api/v1/search"
HN_SEARCH_BY_DATE = "https://hn.algolia.com/api/v1/search_by_date"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# 발췌(excerpt)를 가져와도 로그인벽·페이월·JS에 막히는 곳은 건너뛴다.
EXCERPT_SKIP_HOSTS = {
    "twitter.com", "x.com", "mobile.twitter.com", "mobile.x.com",
    "youtube.com", "www.youtube.com", "youtu.be", "www.youtu.be",
    "instagram.com", "www.instagram.com", "tiktok.com", "www.tiktok.com",
    "imgur.com", "www.imgur.com",
    "nytimes.com", "www.nytimes.com", "wsj.com", "www.wsj.com",
    "bloomberg.com", "www.bloomberg.com", "ft.com", "www.ft.com",
    "economist.com", "www.economist.com", "thetimes.com", "www.thetimes.com",
}

DRAFT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "drafts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "candidate_id": {"type": "STRING"},
                    "title": {"type": "STRING"},
                    "body": {"type": "STRING"},
                    "source_url": {"type": "STRING"},
                    "source_date": {"type": "STRING"},
                    "used_facts": {"type": "STRING"},
                },
                "required": ["candidate_id", "title", "body", "source_url", "source_date", "used_facts"],
            },
        },
        "skipped": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "candidate_id": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
                "required": ["candidate_id", "reason"],
            },
        },
    },
    "required": ["drafts", "skipped"],
}

REPAIR_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "drafts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "candidate_id": {"type": "STRING"},
                    "body": {"type": "STRING"},
                },
                "required": ["candidate_id", "body"],
            },
        }
    },
    "required": ["drafts"],
}


def log(msg: str) -> None:
    print(f"[ai-threads-factory] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def http_get(url: str, timeout: int = 20, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_json(url: str, timeout: int = 30, headers: dict | None = None):
    return json.loads(http_get(url, timeout=timeout, headers=headers).decode("utf-8", "ignore"))


def strip_html(html: str) -> str:
    if not html:
        return ""
    html = re.sub(r"(?is)<(script|style|noscript|svg|template|head)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_iso_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        s2 = s.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# 1) 수집 — Hacker News (Algolia) + RSS
# --------------------------------------------------------------------------- #
def _hn_candidate(h: dict) -> dict | None:
    oid = h.get("objectID")
    if not oid:
        return None
    dt = parse_iso_dt(h.get("created_at") or "")
    if dt is None and h.get("created_at_i"):
        dt = datetime.fromtimestamp(int(h["created_at_i"]), tz=timezone.utc)
    if dt is None:
        return None
    url = (h.get("url") or "").strip() or f"https://news.ycombinator.com/item?id={oid}"
    return {
        "id": f"hn:{oid}",
        "source": "Hacker News",
        "title": (h.get("title") or "").strip(),
        "url": url,
        "date_kst": dt.astimezone(KST).strftime("%Y-%m-%d"),
        "points": int(h.get("points") or 0),
        "comments": int(h.get("num_comments") or 0),
        "story_text": strip_html(h.get("story_text") or "")[:1500],
        "excerpt": "",
    }


def collect_hn(cfg: dict, now: datetime, window_hours: int, exclude: set[str],
               include_extra: bool = True) -> dict[str, dict]:
    since = int(now.timestamp()) - window_hours * 3600
    hcfg = cfg.get("hn", {})
    out: dict[str, dict] = {}

    # (a) 최근 window 시간 내 인기 글 전부 훑기 (search_by_date, 점수 필터)
    page = 0
    max_pages = int(hcfg.get("browse_max_pages", 5))
    min_points = int(hcfg.get("browse_min_points", 5))
    while page < max_pages:
        params = {
            "query": "",
            "tags": "story",
            "numericFilters": f"created_at_i>{since},points>{min_points}",
            "hitsPerPage": 100,
            "page": page,
        }
        try:
            d = http_json(HN_SEARCH_BY_DATE + "?" + urllib.parse.urlencode(params))
        except Exception as e:  # noqa: BLE001
            log(f"HN browse 실패(page {page}): {type(e).__name__} {e}")
            break
        hits = d.get("hits") or []
        if not hits:
            break
        for h in hits:
            c = _hn_candidate(h)
            if c and c["id"] not in exclude and c["id"] not in out:
                out[c["id"]] = c
        nb_pages = int(d.get("nbPages") or 0)
        if page + 1 >= nb_pages:
            break
        page += 1

    # (b) 키워드 검색으로 Show HN / Ask HN 저점 글 보충 (기본 수집으로 후보가 모자랄 때만)
    if not include_extra:
        return out
    for query in hcfg.get("extra_queries", []):
        params = {
            "query": query,
            "tags": "story",
            "numericFilters": f"created_at_i>{since},points>{int(hcfg.get('extra_min_points', 2))}",
            "hitsPerPage": 30,
        }
        try:
            d = http_json(HN_SEARCH + "?" + urllib.parse.urlencode(params))
        except Exception as e:  # noqa: BLE001
            log(f"HN query '{query}' 실패: {type(e).__name__} {e}")
            continue
        for h in d.get("hits") or []:
            c = _hn_candidate(h)
            if c and c["id"] not in exclude and c["id"] not in out:
                out[c["id"]] = c
    return out


def _rss_get_text(el, path: str, ns: dict | None = None) -> str:
    child = el.find(path, ns) if ns else el.find(path)
    if child is None:
        return ""
    return strip_html("".join(child.itertext()))


def collect_rss(cfg: dict, now: datetime, window_hours: int, exclude: set[str]) -> dict[str, dict]:
    since = now - timedelta(hours=window_hours)
    out: dict[str, dict] = {}
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for feed in cfg.get("rss", []):
        try:
            raw = http_get(feed["url"], timeout=25)
            root = ET.fromstring(raw)
        except Exception as e:  # noqa: BLE001
            log(f"RSS '{feed.get('name')}' 실패: {type(e).__name__} {e}")
            continue

        entries = root.findall("a:entry", ns)
        items = []
        if entries:
            for e in entries:
                title = _rss_get_text(e, "a:title", ns)
                link_el = e.find("a:link", ns)
                url = (link_el.get("href") if link_el is not None else "") or _rss_get_text(e, "a:id", ns)
                dt = parse_iso_dt(_rss_get_text(e, "a:updated", ns) or _rss_get_text(e, "a:published", ns))
                summary = _rss_get_text(e, "a:summary", ns) or _rss_get_text(e, "a:content", ns)
                items.append((title, url, dt, summary))
        else:
            for it in root.findall(".//item"):
                title = strip_html(it.findtext("title") or "")
                url = (it.findtext("link") or "").strip()
                dt = None
                try:
                    dt = parsedate_to_datetime(it.findtext("pubDate") or "")
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                except Exception:  # noqa: BLE001
                    dt = None
                summary = strip_html(it.findtext("description") or "")
                items.append((title, url, dt, summary))

        for title, url, dt, summary in items:
            if not title or not url.startswith("http") or dt is None:
                continue
            if dt < since or dt > now + timedelta(hours=6):
                continue
            cid = "rss:" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
            if cid in exclude or cid in out:
                continue
            out[cid] = {
                "id": cid,
                "source": feed.get("name", "RSS"),
                "title": title,
                "url": url,
                "date_kst": dt.astimezone(KST).strftime("%Y-%m-%d"),
                "points": None,
                "comments": None,
                "story_text": "",
                "excerpt": summary[:1200],
            }
    return out


# --------------------------------------------------------------------------- #
# 2) 선별 — 관련도 점수
# --------------------------------------------------------------------------- #
def _compile(kws: list[str]) -> list[re.Pattern]:
    res = []
    for k in kws:
        k = k.strip().lower()
        if not k:
            continue
        res.append(re.compile(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])"))
    return res


class Scorer:
    def __init__(self, cfg: dict):
        self.ai = _compile(cfg.get("ai_keywords", []))
        self.prac = _compile(cfg.get("practical_keywords", []))
        self.tool = _compile(cfg.get("tool_keywords", []))
        self.noise = _compile(cfg.get("noise_keywords", []))

    def ai_related(self, c: dict) -> bool:
        """AI 관련인지는 제목(+HN 본문)에서 판단한다. 본문 발췌의 사이트 메뉴 문구로 통과하지 않게."""
        head = f"{c.get('title') or ''} {(c.get('story_text') or '')[:300]}".lower()
        if any(r.search(head) for r in self.ai):
            return True
        # RSS 항목은 제목이 짧으므로 요약(excerpt)에서도 본다.
        if c.get("points") is None and c.get("excerpt"):
            return any(r.search(c["excerpt"][:500].lower()) for r in self.ai)
        return False

    def score(self, c: dict) -> float | None:
        if not self.ai_related(c):
            return None
        title = (c.get("title") or "").lower()
        ex = (c.get("excerpt") or "")[:600].lower()
        tp = sum(1 for r in self.prac if r.search(title))
        tt = sum(1 for r in self.tool if r.search(title))
        ep = sum(1 for r in self.prac if r.search(ex))
        noise = sum(1 for r in self.noise if r.search(title))  # 뉴스/논쟁 신호는 제목에서만
        pts = c.get("points") or 0
        show_ask = 3.0 if title.startswith(("show hn", "ask hn")) else 0.0
        return (8.0 * min(tp, 2) + 5.0 * min(tt, 2) + 2.0 * min(ep, 2) + show_ask
                + 2.5 * math.log2(pts + 2) - 7.0 * min(noise, 3))


def fetch_excerpt(url: str, max_chars: int = 1200, timeout: int = 8) -> str:
    try:
        p = urllib.parse.urlparse(url)
    except Exception:  # noqa: BLE001
        return ""
    host = (p.netloc or "").lower()
    if host in EXCERPT_SKIP_HOSTS or host.removeprefix("www.") in EXCERPT_SKIP_HOSTS:
        return ""
    try:
        raw = http_get(url, timeout=timeout, headers={"Accept": "text/html,application/xhtml+xml,text/plain"})
    except Exception:  # noqa: BLE001
        return ""
    if len(raw) > 800_000:
        raw = raw[:800_000]
    m = re.search(rb'charset=["\']?([\w-]+)', raw[:5000], re.I)
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try:
        html = raw.decode(enc, "ignore")
    except Exception:  # noqa: BLE001
        html = raw.decode("utf-8", "ignore")
    mm = re.search(r"(?is)<article[^>]*>(.*?)</article>", html) or re.search(r"(?is)<main[^>]*>(.*?)</main>", html)
    body = mm.group(1) if mm else html
    text = strip_html(body)
    if len(text) < 80:  # <article>/<main> 추출이 비면 전체로 다시
        text = strip_html(html)
    return text[:max_chars]


def fetch_hn_thread_excerpt(hn_id: str, max_chars: int = 1200) -> str:
    """Ask HN·Show HN 텍스트 글: 본문 + 상위 댓글 3개를 발췌로 만든다 (HN Firebase API)."""
    try:
        it = http_json(f"https://hacker-news.firebaseio.com/v0/item/{hn_id}.json", timeout=15)
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(it, dict):
        return ""
    parts = []
    st = strip_html(it.get("text") or "")
    if st:
        parts.append("본문: " + st[:400])
    for kid in (it.get("kids") or [])[:3]:
        try:
            k = http_json(f"https://hacker-news.firebaseio.com/v0/item/{kid}.json", timeout=10)
            t = strip_html((k or {}).get("text") or "")
            if t:
                parts.append("댓글: " + t[:300])
        except Exception:  # noqa: BLE001
            continue
    return "\n".join(parts)[:max_chars]


def shortlist(cfg: dict, scorer: Scorer, pool: dict[str, dict], pool_size: int = 18) -> list[dict]:
    """제목만으로 1차 점수 → 상위 pool_size 건만 본문 발췌를 받고 다시 점수."""
    first = []
    for c in pool.values():
        s = scorer.score(c)
        if s is not None:
            first.append((s, c))
    first.sort(key=lambda x: -x[0])
    top = [c for _, c in first[:pool_size]]
    if not top:
        return []

    def _job(c: dict):
        if c.get("excerpt"):
            return c
        if c["id"].startswith("hn:") and c["url"].startswith("https://news.ycombinator.com/item"):
            c["excerpt"] = fetch_hn_thread_excerpt(c["id"].split(":", 1)[1]) or (c.get("story_text") or "")
        else:
            c["excerpt"] = fetch_excerpt(c["url"]) or (c.get("story_text") or "")
        return c

    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(_job, top))

    rescored = []
    for c in top:
        if len((c.get("excerpt") or "").strip()) < 60:  # 발췌가 없으면 사실 확인 불가 → 후보에서 뺀다
            continue
        s = scorer.score(c)
        if s is not None:
            rescored.append((s, c))
    rescored.sort(key=lambda x: -x[0])
    return [c for _, c in rescored]


def pick_candidates(cfg: dict, scorer: Scorer, ranked: list[dict], limit: int) -> list[dict]:
    """점수 상위 + 화제글(점수 상위 2건)을 합쳐 최종 후보 목록을 만든다."""
    picked = ranked[:limit]
    picked_ids = {c["id"] for c in picked}
    by_points = sorted(ranked, key=lambda c: -(c.get("points") or 0))
    for c in by_points[:2]:
        if c["id"] in picked_ids:
            continue
        if len(picked) >= limit:
            picked[-1] = c  # 최하위 점수 1건을 화제글로 교체
        else:
            picked.append(c)
        picked_ids = {x["id"] for x in picked}
    return picked


def build_user_prompt(cfg: dict, candidates: list[dict]) -> str:
    lines = [
        f"오늘 날짜(한국시간): {datetime.now(KST).strftime('%Y-%m-%d')}",
        f"주제: {cfg.get('topic', '')}",
        "",
        "아래 '해외 사례 후보' 중에서 스레드 초안으로 쓸 것을 골라 JSON으로 반환하라.",
        "각 후보의 excerpt는 원문 페이지(또는 HN 본문)에서 기계적으로 긁어낸 일부다. excerpt에 없는 사실은 쓰지 말 것.",
        "excerpt가 비어 있으면 사실 확인이 안 되므로 skipped로 보낸다.",
        "",
    ]
    for i, c in enumerate(candidates, 1):
        lines.append(f"[후보 {i}]")
        lines.append(f"id: {c['id']}")
        lines.append(f"source: {c['source']}")
        lines.append(f"title: {c['title']}")
        lines.append(f"url: {c['url']}")
        lines.append(f"date_kst: {c['date_kst']}")
        if c.get("points") is not None:
            lines.append(f"points: {c['points']} / comments: {c['comments']}")
        st = (c.get("story_text") or "").strip()
        if st:
            lines.append(f"story_text: {st[:900]}")
        ex = (c.get("excerpt") or "").strip()
        lines.append(f"excerpt: {ex[:1000] if ex else '(없음)'}")
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 3) Gemini 호출
# --------------------------------------------------------------------------- #
def _extract_json(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    i, j = t.find("{"), t.rfind("}")
    if i >= 0 and j > i:
        return t[i:j + 1]
    return t


def call_gemini(api_key: str, models: list[str], system_text: str, user_text: str,
                schema: dict, max_output_tokens: int = 6000, temperature: float = 0.7) -> tuple[dict, str]:
    models = list(models)
    payload = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": [{"role": "user", "parts": [{"text": user_text}]}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    data_bytes = json.dumps(payload).encode("utf-8")
    last_err = "unknown"
    for attempt in range(3):
        for model in list(models):
            req = urllib.request.Request(
                GEMINI_URL.format(model=model), data=data_bytes,
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    data = json.loads(r.read().decode("utf-8", "ignore"))
                cand = (data.get("candidates") or [{}])[0]
                parts = (cand.get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts)
                parsed = json.loads(_extract_json(text))
                return parsed, model
            except urllib.error.HTTPError as e:  # noqa: PERF203
                detail = e.read().decode("utf-8", "ignore")[:160].replace("\n", " ")
                last_err = f"{model}: HTTP {e.code} {detail}"
                log(f"Gemini {model} → HTTP {e.code} (다음 모델/재시도)")
                if e.code in (400, 401, 403, 404):
                    if model in models and e.code == 404:
                        models.remove(model)  # 이 모델은 이 키로 못 씀
                    if e.code in (401, 403):
                        raise RuntimeError(f"Gemini 인증 실패({e.code}) — GEMINI_API_KEY 시크릿을 확인하세요") from e
                    continue
                time.sleep(2)
            except Exception as e:  # noqa: BLE001
                last_err = f"{model}: {type(e).__name__} {e}"
                log(f"Gemini {model} → {type(e).__name__} {str(e)[:120]}")
                time.sleep(2)
        if not models:
            break
        time.sleep(min(20, 5 * (attempt + 1)))
    raise RuntimeError(f"Gemini 호출 실패 — {last_err}")


# --------------------------------------------------------------------------- #
# 4) 검증 · 보정
# --------------------------------------------------------------------------- #
def validate_drafts(cfg: dict, by_id: dict[str, dict], drafts: list[dict]) -> tuple[list[dict], list[tuple[str, str]], list[dict]]:
    max_chars = int(cfg.get("max_chars", 500))
    banned = cfg.get("banned_in_body", [])
    ok: list[dict] = []
    rejected: list[tuple[str, str]] = []
    over: list[dict] = []
    used: set[str] = set()
    for d in drafts:
        cid = str(d.get("candidate_id") or "").strip()
        c = by_id.get(cid)
        if not c:
            rejected.append((cid, "알 수 없는 후보 id"))
            continue
        if cid in used:
            rejected.append((cid, "중복 id"))
            continue
        body = str(d.get("body") or "").strip()
        url = str(d.get("source_url") or "").strip()
        date = str(d.get("source_date") or "").strip()
        if url != c["url"]:
            rejected.append((cid, "source_url이 후보와 다름"))
            continue
        if c["url"] not in body:
            rejected.append((cid, "본문에 원문 URL 없음"))
            continue
        if not c["date_kst"] or c["date_kst"] not in body:
            rejected.append((cid, "본문에 원문 날짜 없음"))
            continue
        if date != c["date_kst"]:
            rejected.append((cid, f"source_date 불일치({date})"))
            continue
        bad = [b for b in banned if b in body]
        if bad:
            rejected.append((cid, f"금지 표현 감지: {bad}"))
            continue
        if len(body) < 120:
            rejected.append((cid, "본문이 너무 짧음"))
            continue
        d = dict(d)
        d["body"] = body
        d["_chars"] = len(body)
        if len(body) > max_chars:
            over.append(d)
        ok.append(d)
        used.add(cid)
    return ok, rejected, over


def repair_over_limit(api_key: str, models: list[str], over: list[dict], max_chars: int) -> list[dict]:
    """500자 초과 초안을 한 번 더 Gemini에 보내 줄인다. 실패하면 원본 유지."""
    if not over:
        return []
    system_text = (
        "너는 한국어 편집자다. 아래 스레드 초안 본문들을 **글자 수만** 줄여서 다시 쓴다. "
        f"각 본문은 URL·줄바꿈·공백 포함 {max_chars}자 이내여야 한다. "
        "원문 출처 URL, 괄호 안 날짜, 3줄 프롬프트(1) 2) 3)), 마지막 댓글 유도 질문은 그대로 유지한다. "
        "사실과 숫자는 바꾸지 않는다. JSON으로 반환하라."
    )
    user = "\n\n".join(
        f"[candidate_id: {d['candidate_id']}] ({len(d['body'])}자 → {max_chars}자 이내)\n{d['body']}" for d in over
    )
    try:
        res, _ = call_gemini(api_key, models, system_text, user, REPAIR_SCHEMA, max_output_tokens=4000, temperature=0.3)
    except Exception as e:  # noqa: BLE001
        log(f"초과 본문 줄이기 실패(원본 유지): {e}")
        return []
    out = []
    for item in res.get("drafts") or []:
        cid = str(item.get("candidate_id") or "").strip()
        body = str(item.get("body") or "").strip()
        src = next((d for d in over if d["candidate_id"] == cid), None)
        if not src or not body:
            continue
        if src["source_url"] not in body or src["source_date"] not in body:
            continue
        out.append({"candidate_id": cid, "body": body})
    return out


# --------------------------------------------------------------------------- #
# 5) 출력 — 마크다운 · Summary · Issue
# --------------------------------------------------------------------------- #
def render_markdown(cfg: dict, date_str: str, drafts: list[dict], rejected: list[tuple[str, str]],
                    by_id: dict[str, dict], stats: dict) -> str:
    max_chars = int(cfg.get("max_chars", 500))
    L: list[str] = []
    L.append(f"# 🧵 스레드 복붙 초안 — {date_str} (KST)")
    L.append("")
    L.append("> 해외 AI 사례 자동 공장이 만든 **수동 게시용** 초안입니다. 자동 게시는 하지 않습니다.")
    L.append(
        f"> 수집 {stats['collected']}건 · 후보 {stats['candidates']}건 검토 · 초안 {len(drafts)}건 · "
        f"모델 `{stats['model']}` · 최근 {stats['window_hours']}시간"
    )
    L.append("")
    for i, d in enumerate(drafts, 1):
        c = by_id.get(d["candidate_id"], {})
        pts = c.get("points")
        meta = [f"<{d['source_url']}>", f"원문 날짜 {d['source_date']}"]
        if pts is not None:
            meta.append(f"HN {pts}점 · 댓글 {c.get('comments', 0)}")
        else:
            meta.append(str(c.get("source") or "RSS"))
        meta.append(f"**{d['_chars']}자**")
        if d["_chars"] > max_chars:
            meta.append(f"⚠ {max_chars}자 초과 — 게시 전 1~2문장 줄이기")
        L.append(f"## {i}. {d['title']}")
        L.append("")
        L.append("- " + " · ".join(meta))
        L.append("")
        L.append("**복붙 본문**")
        L.append("")
        L.append("````text")
        L.append(d["body"])
        L.append("````")
        L.append("")
        if d.get("used_facts"):
            L.append(f"**근거 메모**: {d['used_facts']}")
            L.append("")
    if rejected:
        L.append("---")
        L.append("")
        L.append("### 건너뛴 후보")
        L.append("")
        for cid, reason in rejected:
            c = by_id.get(cid, {})
            L.append(f"- {c.get('title') or cid} — {reason}")
        L.append("")
    return "\n".join(L) + "\n"


def append_summary(md: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(md)
    except Exception as e:  # noqa: BLE001
        log(f"Summary 기록 실패: {e}")


def create_or_update_issue(token: str, repo: str, date_str: str, title: str, body: str) -> str:
    marker = f"<!-- ai-threads-factory:{date_str} -->"
    body = body.rstrip() + f"\n\n{marker}\n"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
        "Content-Type": "application/json",
    }
    api = f"https://api.github.com/repos/{repo}/issues"

    # 같은 날짜 이슈가 이미 있으면 본문만 갱신, 없으면 새로 만든다.
    try:
        existing = http_json(api + "?state=all&per_page=30", headers=headers)
    except Exception as e:  # noqa: BLE001
        log(f"이슈 목록 조회 실패: {e}")
        existing = []
    for it in existing if isinstance(existing, list) else []:
        if it.get("pull_request"):
            continue
        if marker in (it.get("body") or ""):
            req = urllib.request.Request(
                f"{api}/{it['number']}", data=json.dumps({"body": body}).encode("utf-8"),
                headers=headers, method="PATCH",
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.loads(r.read())
            return res.get("html_url", "")

    req = urllib.request.Request(
        api, data=json.dumps({"title": title, "body": body}).encode("utf-8"), headers=headers, method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        res = json.loads(r.read())
    return res.get("html_url", "")


# --------------------------------------------------------------------------- #
# 6) seen.json
# --------------------------------------------------------------------------- #
def load_seen(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("seen", {})
    except Exception:  # noqa: BLE001
        return {}


def save_seen(path: Path, seen: dict, limit: int) -> None:
    items = sorted(seen.items(), key=lambda kv: str(kv[1].get("ts", "")), reverse=True)[:limit]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"updated_at": datetime.now(KST).isoformat(timespec="seconds"), "seen": dict(items)},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="해외 AI 사례 → 스레드 복붙 초안 자동 공장")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    ap.add_argument("--date", default=None, help="초안 파일 날짜 YYYY-MM-DD (기본: 오늘 KST)")
    ap.add_argument("--drafts", type=int, default=None, help="초안 최대 개수 (기본: config.draft_count)")
    ap.add_argument("--candidates", type=int, default=None, help="검토할 후보 수 (기본: config.candidate_limit)")
    ap.add_argument("--dry-run", action="store_true", help="수집·선별까지만 하고 LLM 호출 안 함")
    ap.add_argument("--no-issue", action="store_true", help="GitHub Issue 생성 건너뛰기")
    ap.add_argument("--no-state", action="store_true", help="state/seen.json 갱신 안 함")
    ap.add_argument("--no-write", action="store_true", help="drafts/ 파일 저장 안 함")
    args = ap.parse_args(argv)

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    now = datetime.now(KST)
    date_str = args.date or now.strftime("%Y-%m-%d")
    draft_count = args.drafts if args.drafts is not None else int(os.environ.get("DRAFT_LIMIT") or cfg.get("draft_count", 3))
    candidate_limit = args.candidates or int(cfg.get("candidate_limit", 10))
    dry_run = args.dry_run or os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    models = list(cfg.get("models") or ["gemini-3.5-flash-lite"])
    prompt_file = ROOT / cfg.get("prompt_file", "prompts/threads_ko.md")
    system_text = prompt_file.read_text(encoding="utf-8")
    system_text = (
        system_text.replace("{{TOPIC}}", cfg.get("topic", ""))
        .replace("{{AUDIENCE}}", cfg.get("audience", ""))
        .replace("{{MAX_CHARS}}", str(cfg.get("max_chars", 500)))
        .replace("{{DRAFT_COUNT}}", str(draft_count))
    )

    seen_path = ROOT / "state" / "seen.json"
    seen = load_seen(seen_path)
    scorer = Scorer(cfg)

    windows = [int(cfg.get("window_hours", 48))]
    fb = int(cfg.get("fallback_window_hours", windows[0]))
    if fb > windows[0]:
        windows.append(fb)

    attempted: set[str] = set()
    final_drafts: list[dict] = []
    final_skipped: list[tuple[str, str]] = []
    final_by_id: dict[str, dict] = {}
    stats = {"collected": 0, "candidates": 0, "model": "-", "window_hours": windows[0]}

    for window_hours in windows:
        if len(final_drafts) >= draft_count:
            break
        pool: dict[str, dict] = {}
        pool.update(collect_hn(cfg, now, window_hours, set(seen) | attempted, include_extra=False))
        pool.update(collect_rss(cfg, now, window_hours, set(seen) | attempted))
        log(f"수집(최근 {window_hours}h): {len(pool)}건")

        if not pool:
            continue
        ranked = shortlist(cfg, scorer, pool, pool_size=24)
        if len(ranked) < candidate_limit:
            # 인기 글에서 후보가 모자라면 키워드 검색(Show HN·Ask HN 저점 글)으로 보충
            extra = collect_hn(cfg, now, window_hours, set(seen) | attempted | set(pool), include_extra=True)
            if extra:
                pool.update(extra)
                ranked = shortlist(cfg, scorer, pool, pool_size=24)
                log(f"키워드 검색 보충 후 수집 {len(pool)}건")
        log(f"AI 관련 점수 통과: {len(ranked)}건")
        if not ranked:
            continue
        candidates = pick_candidates(cfg, scorer, ranked, candidate_limit)
        attempted.update(c["id"] for c in candidates)
        log("후보: " + " | ".join(f"{c['title'][:45]}({c.get('points') if c.get('points') is not None else c['source']})" for c in candidates))

        if dry_run:
            for c in candidates:
                log(f"  - [{c['id']}] {c['title']} ({c['url']}) excerpt={len(c.get('excerpt') or '')}자")
            return 0

        if not api_key:
            log("GEMINI_API_KEY 환경변수(깃허브 시크릿)가 없습니다.")
            return 2

        user_prompt = build_user_prompt(cfg, candidates)
        result, used_model = call_gemini(api_key, models, system_text, user_prompt, DRAFT_SCHEMA)
        stats.update(model=used_model, collected=stats["collected"] + len(pool),
                     candidates=stats["candidates"] + len(candidates), window_hours=window_hours)
        log(f"Gemini 모델: {used_model} · 초안 {len(result.get('drafts') or [])}건 · 건너뜀 {len(result.get('skipped') or [])}건")

        by_id = {c["id"]: c for c in candidates}
        remaining = max(0, draft_count - len(final_drafts))
        drafts = list(result.get("drafts") or [])
        drafts.sort(key=lambda d: next((i for i, c in enumerate(candidates) if c["id"] == d.get("candidate_id")), 999))
        drafts = drafts[:remaining]

        ok, rejected, over = validate_drafts(cfg, by_id, drafts)
        if over:
            log(f"{len(over)}건이 {cfg.get('max_chars')}자 초과 — 줄이기 재요청")
            repaired = repair_over_limit(api_key, models, over, int(cfg.get("max_chars", 500)))
            rep_map = {r["candidate_id"]: r["body"] for r in repaired}
            banned = cfg.get("banned_in_body", [])
            for d in ok:
                nb = rep_map.get(d["candidate_id"])
                if not nb:
                    continue
                # 줄인 본문이 URL·날짜·금지어 조건을 지킬 때만 채택한다.
                if (d["source_url"] in nb and d["source_date"] in nb and len(nb) >= 120
                        and not any(x in nb for x in banned)):
                    d["body"] = nb
                    d["_chars"] = len(nb)

        # skipped(LLM 판단) + rejected(검증 탈락)을 합쳐 기록
        skipped = []
        for s in result.get("skipped") or []:
            cid = str(s.get("candidate_id") or "").strip()
            if cid in by_id:
                skipped.append((cid, str(s.get("reason") or "사례 아님")))
        for cid, reason in rejected:
            if cid in by_id and cid not in {x[0] for x in skipped}:
                skipped.append((cid, f"검증 탈락: {reason}"))

        # seen 갱신(LLM이 본 후보 전부) — 성공했을 때만
        if not args.no_state:
            ts = now.isoformat(timespec="seconds")
            for c in candidates:
                st = "drafted" if any(d["candidate_id"] == c["id"] for d in ok) else "skipped"
                seen[c["id"]] = {"ts": ts, "status": st, "title": c["title"][:100], "date": c["date_kst"]}
            save_seen(seen_path, seen, int(cfg.get("seen_limit", 400)))

        have = {d["candidate_id"] for d in final_drafts}
        final_drafts.extend(d for d in ok if d["candidate_id"] not in have)
        final_skipped.extend(skipped)
        final_by_id.update(by_id)

    if dry_run:
        log("후보가 없습니다.")
        return 1

    if not final_drafts:
        log("오늘은 초안으로 쓸 수 있는 사례를 찾지 못했습니다. (후보 전부 skipped)")
        return 1

    md = render_markdown(cfg, date_str, final_drafts, final_skipped, final_by_id, stats)
    if not args.no_write:
        out_path = ROOT / "drafts" / f"{date_str}.md"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        log(f"저장: {out_path.relative_to(ROOT)} ({len(final_drafts)}건)")

    append_summary(md)

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "") or os.environ.get("GH_TOKEN", "")
    if repo and token and not args.no_issue:
        issue_title = f"[스레드 초안] {date_str} · {len(final_drafts)}건"
        try:
            url = create_or_update_issue(token, repo, date_str, issue_title, md)
            log(f"이슈: {url}")
        except Exception as e:  # noqa: BLE001
            log(f"이슈 생성 실패: {type(e).__name__} {e}")
            return 3

    print("\n" + "=" * 70)
    for i, d in enumerate(final_drafts, 1):
        print(f"\n[초안 {i}] {d['title']}  ({d['_chars']}자)  ← {d['source_url']} ({d['source_date']})")
        print("-" * 70)
        print(d["body"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
