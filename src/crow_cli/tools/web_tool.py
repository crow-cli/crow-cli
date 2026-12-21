"""web — search, context, fetch, run: the web, Python-shaped.

Modes:
- ``search`` — ONE query to the Brave Search API -> structured hits (url,
  title, content, published) plus the infoboxes, related-query suggestions
  and spellcheck corrections Brave also returns.
- ``context`` — ONE query to Brave's LLM-context endpoint -> pre-extracted
  passages per source URL under a token budget: grounding without a fetch.
- ``fetch``  — ONE URL -> the whole page: ``.markdown`` (readability +
  markdownify) and ``.html`` (raw), with ``.text`` a windowed rendering.
- ``run``    — ONE URL in a real headless chromium -> the same PageResult,
  but ``.rendered`` and ``.html`` is the DOM after the page's JavaScript ran.
  Plus ``.screenshot`` (a VisionResult in the ImageStore, so a vision model
  SEES the page) and ``.page`` (the live playwright Page).
- ``close``  — shut the kernel's browser down.

One query per call and no pagination, for the same reason: an MCP tool has to
return ONE STRING, so web_search took a list of queries and looped over them
SEQUENTIALLY, and web_fetch sliced pages with start_index/max_length. In a
kernel the model writes ``asyncio.gather(*[web.search(q) for q in qs])``
for real parallelism and ``r.markdown[5000:9000]`` for the next page.

Bodies are STREAMED against a cap, so a 2GB download is refused at 10MB
instead of after it has landed in RAM — the lesson ripgrep taught fs. A
non-text content type raises rather than decoding a PDF into mojibake, and
the error says what to do instead: httpx is ambient, so two lines of cell
code download the bytes with nothing lost.

Extraction prefers Mozilla's Readability.js, which readabilipy drives through
``node`` — measurably better than its pure-Python mode at ~0.8s instead of
~0.1s. Availability is decided HERE, with shutil.which and a directory stat,
rather than by readabilipy's own ``have_node()``: that function runs ``npm
install`` when its node_modules is missing, and npm install does a
PROCESS-WIDE chdir — a network install and a cwd race, triggered lazily by a
fetch, in a kernel where other cells resolve relative paths. Without node,
extraction falls back to pure Python; crow strips the ``<title>`` that mode
leaks into content (markdownify would pass it through as raw HTML) so both
paths produce clean markdown, and ``.extracted`` still tells the truth about
what ran.

The browser is ONE chromium and ONE context for the kernel's lifetime,
started on the first ``run`` — a launch per cell costs ~0.3s and leaks
processes, and the context is what carries cookies between runs — but each
``run`` gets a FRESH page and closes the previous one, so a stale ``.page``
fails loudly instead of silently pointing at the latest navigation.
playwright is imported at call time (the wheel is 47MB because it bundles
the Node driver — playwright-python is JSON-RPC to a node subprocess, not an
FFI binding) and the async API only, because the sync one greenlet-switches
into its own event loop and a cell already runs inside ipykernel's.

Brave Search API at https://api.search.brave.com/res/v1, key from
$BRAVE_API_KEY (~/.agents/crow/.env, load_dotenv'd into every kernel). A
missing key, a 429 (QUOTA_LIMITED = the month's credit is gone; RATE_LIMITED
= per-second, back off) or any non-200 is an ERROR naming Brave's own error
code, never an empty result — "no results" is exactly how a broken backend
hides, and web search is not optional equipment.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from contextlib import suppress
from pathlib import Path

from httpx import AsyncClient, HTTPError

from .register import image_store, subtool
from .results import (
    BrowserClosed,
    PageResult,
    VisionResult,
    WebContextResult,
    WebError,
    WebHit,
    WebInfobox,
    WebSearchResult,
)


_BRAVE_URL = "https://api.search.brave.com/res/v1"
_DEFAULT_LIMIT = 10
_TIMEOUT = 30.0
_MAX_PAGE_BYTES = 10 * 1024 * 1024
_USER_AGENT = "CrowAgent/1.0"
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_TEXT_TYPES = (
    "application/json",
    "application/xml",
    "application/javascript",
    "application/yaml",
    "application/x-yaml",
    "application/x-sh",
    "application/toml",
)

# playwright's own vocabulary for "when is the page done".
_WAIT_UNTIL = ("load", "domcontentloaded", "networkidle", "commit")
_BROWSER_TIMEOUT = 30.0  # seconds; playwright thinks in milliseconds

# Tri-state: None until the first fetch decides, then a bool for the kernel's
# lifetime. node does not come and go mid-session, and the check is a
# which() plus a stat.
_readability: bool | None = None

# Browser handles live in a mutable CELL, not in module globals:
# importlib.reload re-executes this source in the EXISTING module dict, so a
# module-level `_page = None` would drop the handle on every reload() and
# orphan a running chromium — and reload() is both how PRELUDE starts a
# kernel and how the model iterates on tools mid-session. setdefault keeps
# the one container across re-executions, and playwright itself is never
# reloaded (reload() only touches crow_cli.tools.*), so the objects inside it
# stay live.
_state: dict = globals().setdefault("_state", {})
_state.setdefault("lock", asyncio.Lock())


def _use_readability() -> bool:
    """Whether Readability.js can run — decided without asking readabilipy.

    Its own ``have_node()`` spawns ``node -v`` on every call and, when the
    bundled node_modules is missing, runs ``npm install`` — which chdirs the
    whole process. Neither belongs inside a fetch.
    """
    global _readability
    if _readability is None:
        import importlib.util

        spec = importlib.util.find_spec("readabilipy")
        bundled = Path(spec.origin).parent / "javascript" if spec else None
        _readability = (
            shutil.which("node") is not None
            and bundled is not None
            and (bundled / "node_modules").is_dir()
        )
    return _readability


def _mime(content_type: str) -> str:
    return content_type.split(";")[0].strip().lower()


def _is_texty(content_type: str) -> bool:
    """Whether the body is worth decoding as text at all."""
    ct = _mime(content_type)
    if not ct:
        return True  # undeclared: assume text, and sniff for HTML below
    return (
        ct.startswith("text/")
        or ct.endswith("+json")
        or ct.endswith("+xml")
        or ct in _TEXT_TYPES
    )


def _is_html(content_type: str, head: str) -> bool:
    """A DECLARED content type is believed; only an undeclared body is
    sniffed. The MCP tool treated a missing header as HTML, so a JSON API
    that omitted it was fed to readability and came back mangled."""
    ct = _mime(content_type)
    if ct in _HTML_TYPES:
        return True
    if ct:
        return False
    return "<html" in head[:512].lower()


def _cap(limit: int | None) -> int:
    if limit is None:
        return _DEFAULT_LIMIT
    if limit < 0:
        raise WebError(f"limit must be >= 0, got {limit}")
    return int(limit)


def _seconds(timeout: float | None) -> float:
    """Seconds here, milliseconds on the wire: playwright thinks in ms, and
    an argument named timeout= that silently means something different from
    every other duration in this package is a bug factory."""
    if timeout is None:
        return _BROWSER_TIMEOUT
    if timeout <= 0:
        raise WebError(f"timeout must be > 0 seconds, got {timeout}")
    return float(timeout)


_TAG_RE = re.compile(r"<[^>]+>")


def _plain(text: str) -> str:
    """Brave marks query terms with <strong> in descriptions and titles;
    the content field is for reading, not rendering."""
    return _TAG_RE.sub("", text or "").strip()


async def _brave_get(path: str, params: dict) -> dict:
    """One authenticated GET against the Brave Search API, JSON back.

    Non-200 raises with Brave's own error code and detail — the actionable
    half of a 429: QUOTA_LIMITED means the month's credit is gone,
    RATE_LIMITED means back off a second. Same status, different remedy.
    """
    key = os.getenv("BRAVE_API_KEY", "")
    if not key:
        raise WebError(
            "BRAVE_API_KEY is not set — web.search talks to the Brave Search"
            " API. Put the key in ~/.agents/crow/.env (load_dotenv ships it"
            " to every kernel)."
        )
    try:
        # `async with`, unlike the MCP tool, which built an AsyncClient per
        # call and never closed it — one leaked connection pool per search.
        async with AsyncClient(base_url=_BRAVE_URL, timeout=_TIMEOUT) as client:
            response = await client.get(
                path,
                params=params,
                headers={
                    "X-Subscription-Token": key,
                    "Accept": "application/json",
                },
            )
    except HTTPError as e:
        raise WebError(
            f"Brave Search API did not answer {params.get('q')!r}: {e}"
        ) from None
    if response.status_code != 200:
        try:
            err = response.json().get("error", {})
            detail = f"{err.get('code', 'UNKNOWN')}: {err.get('detail', '')}"
        except ValueError:
            detail = response.text[:200]
        raise WebError(
            f"Brave Search API {response.status_code} for {params.get('q')!r}"
            f" — {detail}"
        )
    try:
        return response.json()
    except ValueError as e:
        raise WebError(
            f"Brave Search API answered {params.get('q')!r} with something"
            f" that is not JSON: {e}"
        ) from None



async def _search(query: str, limit: int) -> WebSearchResult:
    # count=20 is Brave's web-search maximum; asking for the max keeps
    # .total/.truncated meaning what they meant under SearXNG (returned
    # before the limit), and one query costs the same at any count.
    data = await _brave_get("/web/search", {"q": query, "count": 20})
    raw = (data.get("web") or {}).get("results") or []
    q = data.get("query") or {}
    altered = str(q.get("altered") or "")
    return WebSearchResult(
        query=query,
        # A slice, not `if i == limit - 1: break` — which returned EVERYTHING
        # when limit was 0.
        hits=[
            WebHit(
                url=str(h.get("url") or ""),
                title=_plain(str(h.get("title") or "")),
                content="\n".join(
                    _plain(s)
                    for s in [
                        h.get("description") or "",
                        *(h.get("extra_snippets") or []),
                    ]
                    if s
                ),
                engines=["brave"],
                published=str(h.get("page_age") or ""),
            )
            for h in raw[:limit]
        ],
        total=len(raw),
        infoboxes=[
            WebInfobox(
                topic=str(ib.get("title") or ""),
                url=str(ib.get("url") or ""),
                content=_plain(str(ib.get("description") or "")),
            )
            for ib in ((data.get("infobox") or {}).get("results") or [])
        ],
        suggestions=[str(s) for s in (q.get("related_queries") or [])],
        corrections=[altered] if altered and altered != query else [],
    )


async def _context(query: str, max_tokens: int) -> WebContextResult:
    data = await _brave_get(
        "/llm/context",
        {"q": query, "maximum_number_of_tokens": max_tokens},
    )
    generic = (data.get("grounding") or {}).get("generic") or []
    return WebContextResult(
        query=query,
        hits=[
            WebHit(
                url=str(g.get("url") or ""),
                title=str(g.get("title") or ""),
                content="\n".join(str(s) for s in (g.get("snippets") or [])),
                engines=["brave"],
            )
            for g in generic
        ],
        sources=data.get("sources") or {},
    )


def _extract(body: str, content_type: str) -> tuple[str, str, bool]:
    """(markdown, title, extracted). Blocking — bs4, and when node is
    available two subprocesses and two temp files — so it runs in a thread.

    The imports are call-time on purpose: PRELUDE reloads every tool module
    on kernel start, and lxml plus bs4 are hundreds of milliseconds a kernel
    that never browses should not pay. Same reasoning as ast-grep in fs.
    """
    if not _is_html(content_type, body):
        return body.strip(), "", False

    import markdownify
    from bs4 import BeautifulSoup
    import readabilipy.simple_json

    try:
        parsed = readabilipy.simple_json.simple_json_from_html_string(
            body, use_readability=_use_readability()
        )
    except Exception:
        # A page readability chokes on is not a failed fetch: the raw body is
        # still the best answer available, and .extracted says what happened.
        return body.strip(), "", False
    title = str(parsed.get("title") or "")
    article = parsed.get("content") or ""
    if not article:
        return body.strip(), title, False
    # readabilipy's pure-Python mode (no node) leaves the <title> element in
    # content — markdownify then passes it through as raw HTML, so a page's
    # title text rode into the markdown wrapped in literal <p> tags. The title
    # is already reported separately; it does not belong in the body.
    soup = BeautifulSoup(article, "html.parser")
    for junk in soup.find_all("title"):
        junk.decompose()
    article = str(soup)
    if not article.strip():
        return body.strip(), title, False
    markdown = markdownify.markdownify(article, heading_style=markdownify.ATX)
    return markdown.strip(), title, True


async def _fetch(url: str, user_agent: str) -> PageResult:
    try:
        async with AsyncClient(follow_redirects=True, timeout=_TIMEOUT) as client:
            async with client.stream(
                "GET", url, headers={"User-Agent": user_agent}
            ) as response:
                status = response.status_code
                content_type = response.headers.get("content-type", "")
                final = str(response.url)
                if status >= 400:
                    raise WebError(
                        f"{status} {response.reason_phrase} for {final}"
                    )
                if not _is_texty(content_type):
                    raise WebError(
                        f"{final} is {_mime(content_type) or 'an undeclared type'},"
                        " not text — web.fetch() reads pages. httpx is ambient:"
                        " async with httpx.AsyncClient() as c:"
                        " Path('f.pdf').write_bytes((await c.get(url)).content)"
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > _MAX_PAGE_BYTES:
                        raise WebError(
                            f"{final} is over"
                            f" {_MAX_PAGE_BYTES // (1024 * 1024)}MB — refusing to"
                            " read the rest of it"
                        )
                    chunks.append(chunk)
                encoding = response.encoding or "utf-8"
    except WebError:
        raise
    except HTTPError as e:
        raise WebError(f"fetching {url} failed: {e}") from None

    body = b"".join(chunks).decode(encoding, errors="replace")
    markdown, title, extracted = await asyncio.to_thread(_extract, body, content_type)
    return PageResult(
        url=final,
        title=title,
        status=status,
        content_type=content_type,
        markdown=markdown,
        html=body,
        extracted=extracted,
    )


async def _shutdown() -> bool:
    """Tear the browser down; report whether one was running.

    Best effort by necessity: a browser that crashed raises when you close
    it, and close() still has to get rid of the driver subprocess — so every
    layer is attempted, page then context then browser then driver, and a
    failure at one layer does not strand the next.
    """
    was_running = _state.get("browser") is not None
    for key, method in (
        ("page", "close"),
        ("context", "close"),
        ("browser", "close"),
        ("pw", "stop"),
    ):
        obj = _state.get(key)
        _state[key] = None
        if obj is None:
            continue
        with suppress(Exception):
            await getattr(obj, method)()
    return was_running


async def _browser_page():
    """A fresh page in the kernel's one context, closing the previous page.

    ONE browser and ONE context for the kernel's lifetime — a launch per cell
    costs ~0.3s and leaks processes, and the context is what makes cookies
    and localStorage survive from one run to the next. But a NEW page per
    run, with the previous one closed, because a shared page is a silent
    trap: verified live, ``r.page`` from an earlier cell was pointing at
    whatever the LATEST run had navigated to, so a selector that happened to
    exist on both pages clicked the wrong thing and one that did not burned
    a 30s timeout. Closing it makes a stale ``.page`` fail loudly with
    playwright's own "Page has been closed".
    """
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    try:
        if _state.get("browser") is None:
            if _state.get("pw") is None:
                _state["pw"] = await async_playwright().start()
            _state["browser"] = await _state["pw"].chromium.launch()
        if _state.get("context") is None:
            _state["context"] = await _state["browser"].new_context()
        old = _state.get("page")
        if old is not None and not old.is_closed():
            with suppress(Exception):
                await old.close()
        _state["page"] = await _state["context"].new_page()
    except PlaywrightError as e:
        # A missing browser binary surfaces here with playwright's own
        # "please run playwright install" text, which is kept verbatim: it
        # is the instruction the reader needs.
        await _shutdown()
        raise WebError(f"cannot start a browser: {e}") from None
    return _state["page"]


def _store_shot(png: bytes, source: str) -> VisionResult:
    """A screenshot into the ImageStore, via the same path vision takes.

    Capped for the same reason: the viewport is 1280x720 by default but
    ``r.page.set_viewport_size`` is ambient, and a 3000px shot is bytes no
    vision model wants. Going through vision's own helpers means the key is
    content-addressed identically, so a screenshot dedupes against a
    webcam capture or a file read of the same image.
    """
    import cv2
    import numpy as np

    from .vision_tool import _cap_resolution, _encode, _store

    frame = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise WebError("the browser returned a screenshot cv2 cannot decode")
    frame = _cap_resolution(frame)
    height, width = frame.shape[:2]
    return _store(_encode(frame, "image/png"), "image/png", width, height, source)


async def _run(
    url: str, wait_until: str, timeout: float, screenshot: bool
) -> PageResult:
    from playwright.async_api import Error as PlaywrightError

    if screenshot and image_store() is None:
        # Before launching anything: a browser with nowhere to put the
        # artifact is a wasted 0.3s and a confusing failure.
        raise WebError(
            "no ImageStore configured for this kernel (begin_cell got no"
            " images_dir), so a screenshot has nowhere to go — pass"
            " screenshot=False, or run under the execute server, which"
            " injects one"
        )

    async with _state["lock"]:
        # One page, so concurrent runs are serialized rather than
        # interleaved: two gotos racing on one page would leave both results
        # describing whichever navigation landed last. gather() over run
        # still works, it just goes one at a time — and a model that wants
        # real tabs opens them itself (r.page.context.new_page()).
        page = await _browser_page()
        try:
            response = await page.goto(
                url, wait_until=wait_until, timeout=timeout * 1000
            )
            status = response.status if response is not None else 0
            # A PageResult is a page that was RETRIEVED. fetch raises on
            # >= 400, so run raises too, or .status would mean two different
            # things in two modes of one tool — and a 404 body read as
            # content is a worse mistake than a caught error. Error bodies
            # stay reachable the ambient way: httpx, or playwright itself.
            if status >= 400:
                raise WebError(f"{status} {response.status_text} for {page.url}")
            content_type = (
                response.headers.get("content-type", "")
                if response is not None
                else ""
            )
            final = page.url
            html = await page.content()
            title = await page.title()
            png = await page.screenshot() if screenshot else None
        except WebError:
            raise
        except PlaywrightError as e:
            raise WebError(f"the browser failed on {url}: {e}") from None
        shot = (
            await asyncio.to_thread(_store_shot, png, url) if png is not None else None
        )

    # Outside the lock: extraction is the slow half (two subprocesses when
    # node runs) and it no longer touches the browser. The DOM is HTML
    # whatever the server claimed it was — that is the whole point of
    # rendering it — so the declared content type is not consulted.
    markdown, parsed_title, extracted = await asyncio.to_thread(
        _extract, html, "text/html"
    )
    return PageResult(
        url=final,
        title=title or parsed_title,
        status=status,
        content_type=content_type,
        markdown=markdown,
        html=html,
        extracted=extracted,
        rendered=True,
        screenshot=shot,
        page=page,
    )


async def _close() -> BrowserClosed:
    async with _state["lock"]:
        return BrowserClosed(was_running=await _shutdown())


class Web:
    """Search the web, ground a query, fetch a page, or render one in a browser.

    search or context? search returns links to go read; context (Brave's
    LLM-context endpoint) returns the reading itself — pre-extracted
    passages per source under a token budget, no fetch round-trips.

    fetch or run? fetch is httpx: fast, no browser, right for anything
    server-rendered. run is chromium: slower, and the only way to get what
    JavaScript builds or to be seen as a browser rather than a bot.
    ``.rendered`` on the result says which one happened.

    The browser is one chromium and one context for the kernel's lifetime,
    and ``.page`` is live in the next cell — click, type, wait_for_selector,
    then read the settled DOM. The NEXT ``run`` closes it and opens a fresh
    page (cookies and storage survive; the context is the same).
    ``web.close()`` shuts it all down.

    The model sees only what the cell PRINTS — ``print(r.text)`` after any
    method. ``.markdown`` is the WHOLE page: slice it rather than paginating,
    and gather several searches (``asyncio.gather(*[web.search(q) for q in
    qs])``) rather than passing a list. A degraded backend RAISES — WebError
    names Brave's own error code — so thin results mean refine the query.
    """

    @staticmethod
    @subtool(tool="web", mode="search")
    async def search(target: str | None = None, limit: int | None = None) -> WebSearchResult:
        """Search the web via the Brave Search API. Returns WebSearchResult
        (.hits, .urls, .infoboxes, .suggestions, .corrections, .total,
        .truncated). Verified live: hits carry description + extra_snippets
        as .content, page_age as .published, engines=["brave"].

        Args:
            target: the query. Required (a blank query is a caller bug).
            limit: hits to keep (default 10; Brave returns at most 20).

        Raises:
            WebError: missing/blank target, negative limit, missing
                BRAVE_API_KEY, or Brave non-200 — 429 QUOTA_LIMITED is the
                month's credit gone, RATE_LIMITED is per-second backoff.
        """
        target = (target or "").strip()
        if not target:
            raise WebError("web.search requires target= a query to search for")
        return await _search(target, _cap(limit))

    @staticmethod
    @subtool(tool="web", mode="context")
    async def context(target: str | None = None, max_tokens: int | None = None) -> WebContextResult:
        """Ground a query via Brave's LLM-context endpoint: pre-extracted
        passages per source URL, no fetch needed. Returns WebContextResult
        (.hits with .content = joined snippets, .urls, .sources, .text).

        Args:
            target: the query. Required.
            max_tokens: approximate total snippet budget (default 8192;
                Brave's range is 1024-32768).

        Raises:
            WebError: missing/blank target, out-of-range max_tokens, missing
                BRAVE_API_KEY, or Brave non-200 (same codes as search).
        """
        target = (target or "").strip()
        if not target:
            raise WebError("web.context requires target= a query")
        tokens = 8192 if max_tokens is None else int(max_tokens)
        if not 1024 <= tokens <= 32768:
            raise WebError(f"max_tokens must be 1024-32768, got {tokens}")
        return await _context(target, tokens)

    @staticmethod
    @subtool(tool="web", mode="fetch")
    async def fetch(target: str | None = None, user_agent: str | None = None) -> PageResult:
        """Fetch a page with httpx (no browser). Returns PageResult (.markdown,
        .html, .title, .url, .status, .content_type, .extracted, .chars, .text).

        Args:
            target: the URL, scheme included ("example.com" alone is an error,
                not a guess). Required.
            user_agent: default "CrowAgent/1.0". Some sites block obvious bots;
                for those, web.run is the answer.

        Raises:
            WebError: missing/blank target, DNS/TLS/timeout/missing-scheme,
                HTTP >= 400, a non-text content type, or a body over 10MB.
        """
        target = (target or "").strip()
        if not target:
            raise WebError("web.fetch requires target= a URL")
        return await _fetch(target, user_agent or _USER_AGENT)

    @staticmethod
    @subtool(tool="web", mode="run")
    async def run(
        target: str | None = None,
        wait_until: str | None = None,
        timeout: float | None = None,
        screenshot: bool | None = None,
    ) -> PageResult:
        """Render a page in chromium. Returns PageResult (as fetch, plus
        .rendered, .screenshot a VisionResult, and .page the live Page).

        Args:
            target: the URL, scheme included. Required.
            wait_until: when the page counts as done — "load" (default),
                "domcontentloaded", "networkidle", "commit".
            timeout: seconds to allow the navigation (default 30).
            screenshot: default True — a PNG of the viewport into the
                ImageStore, riding the row as an image block. Pass False in a
                loop over URLs.

        Raises:
            WebError: missing/blank target, unknown wait_until, non-positive
                timeout, a browser that cannot start, a page that will not
                load, or a screenshot with no ImageStore.
        """
        target = (target or "").strip()
        if not target:
            raise WebError("web.run requires target= a URL")
        wait = wait_until or "load"
        if wait not in _WAIT_UNTIL:
            raise WebError(
                f"unknown wait_until {wait!r} — expected one of:"
                f" {', '.join(_WAIT_UNTIL)}"
            )
        return await _run(
            target, wait, _seconds(timeout), True if screenshot is None else screenshot
        )

    @staticmethod
    @subtool(tool="web", mode="close")
    async def close() -> BrowserClosed:
        """Shut down the kernel's browser and context. Returns BrowserClosed
        (.was_running)."""
        return await _close()


web = Web
