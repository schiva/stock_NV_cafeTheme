import asyncio, os, re, json
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse, urlunparse, parse_qsl

from playwright.async_api import async_playwright, Error, TimeoutError

CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36"
)

STATE_PATH = "storage_state.json"   # 로그인 세션 저장 파일
DATA_DIR  = Path("./data")
DATA_DIR.mkdir(exist_ok=True)

# 문서의 제목 포맷 예시를 정규식으로 정리 (공지/무관 제목은 제외)
TITLE_PATTERNS = [
    r"\d{1,2}월\s*\d{1,2}일\s*오전장\s*특징테마",
    r"\d{1,2}월\s*\d{1,2}일\s*특징테마",
    r"\d{1,2}월\s*\d{1,2}일\s*일자별\s*테마주",
    r"\d{1,2}월\s*\d{1,2}일\s*.*주\s*신고가",
    r"\d{1,2}월\s*\d{1,2}일\s*핫이슈.*관련주",
]
TITLE_REGEX = re.compile("|".join(f"(?:{p})" for p in TITLE_PATTERNS), re.IGNORECASE)

def normalize_filename(s: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|]", "_", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:120]  # 지나치게 길면 컷

def strip_img_resize_params(url: str) -> str:
    """
    네이버 카페 원본 이미지 URL에서 '?type=w800' 등 리사이즈 파라미터를 제거해 원본에 가깝게.
    """
    parsed = urlparse(url)
    if not parsed.query:
        return url
    # 일부 파라미터는 유지해야 할 수도 있으나 일반적으로 type/width 관련 제거
    qs = [(k, v) for k, v in parse_qsl(parsed.query) if k.lower() not in ("type", "w", "h", "width", "height")]
    return urlunparse(parsed._replace(query="&".join(f"{k}={v}" for k, v in qs)))

async def ensure_login_state(page):
    """
    최초 1회 수동 로그인 → storage_state.json 저장.
    이후부터는 저장된 state를 써서 자동 로그인.
    """
    if os.path.exists(STATE_PATH):
        return  # 이미 있음

    await page.goto("https://www.naver.com", wait_until="domcontentloaded")
    print("브라우저에서 네이버 로그인을 완료한 뒤 이 터미널로 돌아와 Enter를 눌러주세요.")
    input()
    # 로그인 완료 후 세션 저장
    await page.context.storage_state(path=STATE_PATH)
    print(f"✅ 로그인 세션 저장 완료: {STATE_PATH}")

async def make_context(p):
    """
    저장된 storage_state가 있으면 재사용, 없으면 빈 컨텍스트.
    (중요) BrowserType가 아니라 Browser에서 new_context를 호출해야 함.
    """
    browser = await p.chromium.launch(headless=False)  # 필요시 True로 변경
    context = await browser.new_context(
        user_agent=CHROME_USER_AGENT,
        storage_state=STATE_PATH if os.path.exists(STATE_PATH) else None,
        viewport={"width": 1380, "height": 980},
    )
    # 탐지 회피를 약간 돕는 옵션들
    await context.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
    """)
    # 나중에 닫기 쉽게 browser 핸들을 컨텍스트에 보관
    context._browser = browser  # type: ignore[attr-defined]
    return context

async def get_cafe_main_frame(page):
    """
    네이버 카페 본문은 iframe(#cafe_main) 안에 렌더링됨.
    content_frame()으로 Frame을 얻어야 함.
    """
    try:
        el = await page.wait_for_selector("iframe#cafe_main", timeout=30000)
        frame = await el.content_frame()
        if frame:
            return frame
    except TimeoutError:
        # id가 다르거나 없는 스킨 대응
        pass

    # URL 패턴 기반 후보 (스킨 다양성 대비)
    for f in page.frames:
        u = (f.url or "").lower()
        if "articlelist" in u or "articleread" in u or "cafe" in u:
            return f

    # 최후 수단: 첫 번째 자식 프레임
    children = page.main_frame.child_frames
    return children[0] if children else None

async def extract_article_list(frame):
    """
    게시글 리스트에서 (공지 제외, 제목 필터) 후 링크/제목/작성일 수집.
    카페 스킨/형식에 따라 selector는 조정 필요.
    """
    # 공지 제외: 보통 공지행에 'icon_notice' 또는 '공지' 텍스트/뱃지 존재
    results = []

    # 대표적 구조: table.board-list → tbody → tr
    rows = await frame.locator("table.board-list tbody tr").all()
    if not rows:
        # 다른 스킨 대비: 목록형 div 카드
        rows = await frame.locator("div.article-board result-list li, ul.article-board li").all()

    for row in rows:
        try:
            txt = (await row.inner_text()).strip()
        except Exception:
            continue

        if "공지" in txt:
            continue

        # 제목/링크/작성일 추출 (스킨에 맞게 조절 필요)
        title_el = row.locator("a.article").first
        if not await title_el.count():
            title_el = row.locator("a.m-tcol-c").first  # 다른 스킨 대응
        if not await title_el.count():
            title_el = row.locator("a[href*='ArticleRead']").first  # 링크 패턴

        if not await title_el.count():
            continue

        title = (await title_el.inner_text()).strip()
        href  = await title_el.get_attribute("href")

        date_el = row.locator("td.td_date").first
        if not await date_el.count():
            date_el = row.locator("span.date").first
        date_text = (await date_el.inner_text()).strip() if await date_el.count() else ""

        # 제목 패턴 매칭
        if not TITLE_REGEX.search(title):
            continue

        if href and href.startswith("//"):
            href = "https:" + href
        results.append({
            "title": title,
            "href": href,
            "date": date_text,
        })
    return results

async def extract_post_and_save(context, base_page, article):
    """
    게시글 상세 진입 → 이미지(원본) 및 텍스트 저장.
    파일명 규칙: ./data/yyyy-mm-dd_{제목}.(확장자|txt)
    """
    # 날짜 파싱 실패 시 오늘 날짜
    today = datetime.today().strftime("%Y-%m-%d")
    ymd = today
    # 게시판 리스트에 날짜가 있으면 사용 (예: 2025.10.20 → 2025-10-20)
    if article.get("date"):
        d = re.sub(r"[^\d]", "", article["date"])
        if len(d) in (6, 8):  # YYMMDD or YYYYMMDD
            if len(d) == 8:
                y, m, d2 = d[:4], d[4:6], d[6:]
                ymd = f"{y}-{m}-{d2}"

    safe_title = normalize_filename(article["title"])
    # 새 탭/페이지로 열기 (카페 상세는 새 프레임/탭으로 처리될 때가 있음)
    page = await context.new_page()
    try:
        if article["href"]:
            await page.goto(article["href"], wait_until="domcontentloaded")
        else:
            raise Error("링크 없음")
    except Exception:
        # 상대 경로일 수 있으니 base_page의 도메인 기준으로 보완
        base = urlparse(base_page.url)
        href = article.get("href", "")
        if href and href.startswith("/"):
            fixed = urlunparse(base._replace(path=href, query="", fragment=""))
            await page.goto(fixed, wait_until="domcontentloaded")
        else:
            await page.close()
            return

    frame = await get_cafe_main_frame(page) or page
    # 에디터 유형별 이미지/텍스트 선택자 대응
    img_locs = [
        "img.se-image-resource",    # 스마트에디터 3
        "img.se-image",             # 여타 스킨
        "div.se-component-content img",
        "img",                      # 최후
    ]
    text_locs = [
        ".se-main-container",       # SE3 본문
        ".ContentRenderer",         # 카페 개편 스킨
        "#tbody",                   # 구형
        "article",                  # 범용
        "body"                      # 최후
    ]

    # 이미지 URL 수집
    image_urls = []
    for css in img_locs:
        nodes = await frame.locator(css).all()
        for n in nodes:
            src = await n.get_attribute("data-src") or await n.get_attribute("data-lazy-src") or await n.get_attribute("src")
            if not src:
                continue
            image_urls.append(strip_img_resize_params(src))
        if image_urls:
            break

    # 텍스트 본문 수집
    body_text = ""
    for css in text_locs:
        if await frame.locator(css).count():
            try:
                body_text = (await frame.locator(css).inner_text()).strip()
            except Exception:
                body_text = ""
            if body_text:
                break

    # 저장
    if image_urls:
        for idx, url in enumerate(image_urls, 1):
            # 확장자 추정
            ext = ".jpg"
            path_ext = Path(urlparse(url).path).suffix
            if path_ext:
                ext = path_ext.split("?")[0][:6] or ".jpg"

            out = DATA_DIR / f"{ymd}_{safe_title}_{idx}{ext}"
            # 네이버 이미지 직접 다운로드는 referer/쿠키 이슈가 있을 수 있어 Playwright로 fetch
            try:
                resp = await page.request.get(url, headers={"referer": page.url})
                if resp.ok:
                    content = await resp.body()
                    out.write_bytes(content)
                    print(f"🖼  saved: {out}")
            except Exception as e:
                print(f"image save failed: {e}")
    else:
        # 이미지가 없으면 텍스트 저장
        out = DATA_DIR / f"{ymd}_{safe_title}.txt"
        out.write_text(body_text or "(본문 텍스트 미검출)", encoding="utf-8")
        print(f"📝 saved: {out}")

    await page.close()

async def paginate_and_scrape(frame, context, base_page, max_pages=3):
    """
    리스트 페이지 → 추출 → 다음 페이지 이동을 반복.
    max_pages는 안전장치(임시).
    """
    page_count = 0
    while page_count < max_pages:
        page_count += 1
        articles = await extract_article_list(frame)
        print(f"[페이지 {page_count}] 대상 글 수: {len(articles)}")

        for a in articles:
            try:
                await extract_post_and_save(context, base_page, a)
            except Exception as e:
                print(f"post error: {e}")

        # 다음 페이지 이동 (페이지 네비게이션 선택자 카페마다 다를 수 있음)
        next_sel_candidates = [
            "a#nextPage",
            "a.next",
            "a.pgR"  # 구형 스킨
        ]
        clicked = False
        for sel in next_sel_candidates:
            if await frame.locator(sel).count():
                try:
                    await frame.locator(sel).click()
                    # 프레임 내 탐색이므로 프레임 가용 요소 대기
                    await frame.wait_for_load_state("domcontentloaded")
                    clicked = True
                    break
                except Exception:
                    pass

        if not clicked:
            print("다음 페이지 버튼을 찾지 못했거나 마지막 페이지입니다.")
            break

async def main():
    async with async_playwright() as p:
        context = await make_context(p)
        page = await context.new_page()

        # 최초 로그인/세션 저장 (1회)
        await ensure_login_state(page)

        try:
            url = "https://cafe.naver.com/f-e/cafes/26347614/menus/86?viewType=L"
            print("카페 이동 중...")
            await page.goto(url, wait_until="domcontentloaded")
            # 네트워크 유휴까지 조금 더 대기
            try:
                await page.wait_for_load_state("networkidle", timeout=30000)
            except TimeoutError:
                pass
        except Error as e:
            print(f"카페 페이지로 이동 중 오류: {e}")
            await context.close()
            if hasattr(context, "_browser"):
                await context._browser.close()  # type: ignore[attr-defined]
            return

        # 카페 본문 iframe
        frame = await get_cafe_main_frame(page)
        if not frame:
            print("카페 본문 iframe을 찾을 수 없습니다. 스킨/로그인 상태를 확인하세요.")
            await context.close()
            if hasattr(context, "_browser"):
                await context._browser.close()  # type: ignore[attr-defined]
            return

        # 페이징 포함 스크래핑
        await paginate_and_scrape(frame, context, page, max_pages=5)

        await context.close()
        if hasattr(context, "_browser"):
            await context._browser.close()  # type: ignore[attr-defined]

if __name__ == "__main__":
    asyncio.run(main())
