# ai-threads-factory — 해외 AI 사례 → 스레드 복붙 초안 자동 공장

매일 아침 **해외(Hacker News 등)에서 반응이 터진 AI 실전 활용·워크플로·프롬프트·자동화 사례**를 자동으로 모아,
한국 실무(0원·비개발자·작은 회사) 기준으로 각색한 **스레드(Threads) 복붙용 초안**을 만들어 두는 0원 파이프라인입니다.

- 두뇌: **Gemini 무료 API** (`gemini-3.5-flash-lite` → 실패 시 `gemini-3.5-flash` … 자동 전환)
- 손발: **GitHub Actions** (매일 07:30 KST, `workflow_dispatch` 수동 실행 가능)
- 결과물: `drafts/YYYY-MM-DD.md` · **GitHub Issue**(폰 알림용) · GitHub Actions Summary
- **자동 게시는 절대 하지 않습니다.** 초안만 만들어 두고, 사람이 폰에서 복붙해 수동 게시합니다.

## 매일 아침 하는 일 (자동)

1. **수집** — Hacker News Algolia API로 최근 48시간 인기 글(점수순) 전부 훑고, RSS(Simon Willison·OpenAI News) 보조.
2. **선별** — AI 관련도·실전성 점수로 후보 10건을 고르고, 각 후보의 본문 발췌를 가져와 다시 점수.
   (후보가 모자라면 120시간까지 넓히고, 키워드 검색으로 Show HN·Ask HN 글을 보충)
3. **각색** — `prompts/threads_ko.md` 지시문 + 후보 10건을 Gemini에 보내 초안 최대 3건 생성.
   - ① 실패·문제 상황 훅 ② 해외 사례 핵심 ③ 원문 출처 URL·날짜 ④ 한국 실무 기준 각색
   - ⑤ 바로 복붙하는 3줄 프롬프트 ⑥ 댓글 유도 한 줄 (500자 이내)
4. **검증** — 스크립트가 자체 검증: 출처 URL·날짜가 후보와 같은지, 본문에 URL·날짜가 들어갔는지,
   500자 초과 시 한 번 더 줄이기 요청, 금지 표현(나이·연차·서수·인원) 차단.
5. **저장** — `drafts/YYYY-MM-DD.md` 커밋 · GitHub Issue `[스레드 초안] YYYY-MM-DD · N건` 생성 ·
   `state/seen.json`에 본 후보 기록(중복 방지).

## 폰에서 쓰는 법

1. GitHub 앱 알림에서 `[스레드 초안] …` Issue를 연다 (또는 `drafts/최신날짜.md` 열기).
2. `복붙 본문` 코드 블록을 복사한다.
3. Threads 앱에서 **수동으로** 붙여넣고 게시한다. (계정: `@viewpointlap33` 고정)

## 설정 (`config.json` · `prompts/threads_ko.md`)

| 키 | 뜻 |
| --- | --- |
| `window_hours` / `fallback_window_hours` | 1차 수집 범위(48시간) / 초안이 모자랄 때 넓힐 범위(120시간) |
| `candidate_limit` | Gemini에 검토시킬 후보 수(10) |
| `draft_count` | 하루 최대 초안 수(3) |
| `max_chars` | 스레드 한 개 글자 제한(500) |
| `models` | Gemini 모델 우선순위(무료 티어) |
| `hn.extra_queries` | 인기 글만으로 후보가 모자랄 때 쓰는 키워드 검색 |
| `rss` | 보조 RSS/Atom 주소 |
| `ai_keywords` / `practical_keywords` / `tool_keywords` / `noise_keywords` | 선별 점수 규칙 |
| `banned_in_body` | 본문에 들어가면 안 되는 표현 |
| `prompt_file` | 각색 지시문 파일 경로 |

### 다른 용도로 복제하기 (뼈대 하나로 만능)

이 저장소를 복사한 뒤 **`config.json`의 `topic`·`audience`·`hn.extra_queries`·`rss`와
`prompts/threads_ko.md` 지시문 한 장만 바꾸면** 다른 공장이 됩니다.
예: 부동산·정부 발표 → 블로그/스레드 초안, 트렌드·제품 반응 → 쇼츠 대본 뼈대.

## 시크릿

`Settings → Secrets and variables → Actions → New repository secret`

- `GEMINI_API_KEY` — Google AI Studio 무료 키 (이 워크플로가 쓰는 유일한 시크릿)

`GITHUB_TOKEN`은 워크플로가 자동 제공합니다 (`permissions: contents: write, issues: write`).

## 수동 실행

- Actions 탭 → `daily-threads-draft` → **Run workflow**
  - `limit` 비우면 `config.json`의 `draft_count`
  - `dry_run` 체크 시 수집·선별만 하고 Gemini 호출 안 함

로컬 실행 (키는 환경변수로만):

```bash
export GEMINI_API_KEY="..."
python3 fetch_and_draft.py            # 전체 실행 (drafts/ 저장)
python3 fetch_and_draft.py --dry-run  # 수집·선별만
python3 fetch_and_draft.py --no-issue # GitHub Issue 없이 로컬만
```

의존성은 파이썬 표준 라이브러리뿐입니다 (pip install 없음).

## 안전·한계

- 자동 게시 없음 — 초안 파일과 이슈만 만듭니다.
- 없는 숫자·사실을 만들지 않도록 프롬프트에 못 박고, 스크립트가 출처 URL·날짜를 후보와 대조합니다.
  날짜·URL이 없거나 발췌로 확인할 수 없는 후보는 버립니다.
- GitHub 크론은 예정 시각(07:30 KST)보다 몇 분~수십 분 늦게 돌 수 있습니다.
- 무료 Gemini API는 가끔 503(과부하)을 내서 다음 모델로 자동 전환합니다.
- 공개 저장소는 Actions 무료 한도가 사실상 무제한입니다.
