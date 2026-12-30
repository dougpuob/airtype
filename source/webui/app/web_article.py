"""Generic web-article pipeline backed by Trafilatura and Immich.

Flow:
  1. Fetch the page HTML (Chrome TLS impersonation when curl_cffi is available).
  2. Extract the article as Markdown with Trafilatura, keeping images and links.
  3. Collect the image URLs embedded in the Markdown.
  4. Download and upload every image to Immich under the dedicated account,
     tagging each asset with the note GUID so the note owns its images.
  5. Create one passwordless shared link and rewrite image links so Obsidian
     renders the images from Immich.

Images that fail at any step keep their original URL, and the job reports a
warning instead of failing the whole note.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import html
import mimetypes
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Optional

from . import known_sources
from .immich import IMAGE_EXTENSION_BY_CONTENT_TYPE, ImmichClient, ImmichError
from .note_id import note_guid_for_source

MD_GENEDAI_HOST = "md.genedai.me"
USER_AGENT = "Mozilla/5.0 (compatible; AirType WebArticle/1.0)"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CURL_IMPERSONATE = "chrome131"

# How fetch_html talks to a site. Chrome TLS impersonation is the default
# because many sites fingerprint the client. A WAF that rejects that
# fingerprint (CSDN / Yundun returns HTTP 521) is listed here and fetched
# with a normal request instead.
HTML_FETCH_CHROME = "chrome"
HTML_FETCH_PLAIN = "plain"
_HTML_FETCH_BY_HOST_SUFFIX = (
    ("csdn.net", HTML_FETCH_PLAIN),
)

# Hosts the generic pipeline must never fetch: the retired converter host
# and local/private network addresses. (User-visible known sources live in
# known_sources; this is the extra safety boundary for the fallback route.)
BLOCKED_HOSTS = {MD_GENEDAI_HOST, "localhost"}
BLOCKED_HOST_SUFFIXES = (".local", ".localhost")
BLOCKED_HOST_PATTERN = re.compile(
    r"^(127\.|10\.|192\.168\.|169\.254\.|0\.|172\.(1[6-9]|2\d|3[01])\.|::1$)"
)

IMAGE_MARKDOWN_PATTERN = re.compile(r"!\[[^\]]*\]\(\s*(<[^)]*>|[^)\s]+)")
IMAGE_HTML_PATTERN = re.compile(r"<img\b[^>]*?\bsrc=[\"']([^\"']+)[\"']", re.IGNORECASE)
HEADING_PATTERN = re.compile(r"^#{1,3}\s+(.+?)\s*$")


class KnownSourceError(ValueError):
    """Raised when a known-source URL is submitted to the web-article pipeline."""


def blocked_host_reason(url: str) -> str:
    """A user-facing reason when the host must not be fetched, or ""."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return "Could not parse this URL."
    host = (parsed.hostname or "").lower()
    if not host:
        return "The URL has no parseable hostname."
    if host in BLOCKED_HOSTS:
        return f"{host} cannot be fetched through the web-article pipeline."
    if host.endswith(BLOCKED_HOST_SUFFIXES) or BLOCKED_HOST_PATTERN.match(host):
        return f"Private or local address ({host}) cannot be fetched through the web-article pipeline."
    return ""


def extract_image_urls(markdown: str, base_url: str = "") -> list[str]:
    """Ordered, de-duplicated absolute image URLs inside a Markdown document.

    ``data:`` URIs and non-http(s) links are skipped; relative paths are
    resolved against ``base_url`` when it is provided.
    """
    candidates: list[str] = []
    for match in IMAGE_MARKDOWN_PATTERN.finditer(markdown or ""):
        candidates.append(match.group(1).strip().strip("<>"))
    for match in IMAGE_HTML_PATTERN.finditer(markdown or ""):
        candidates.append(match.group(1).strip())

    urls: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate.lower().startswith("data:"):
            continue
        resolved = urllib.parse.urljoin(base_url, candidate) if base_url else candidate
        resolved = resolved.strip()
        if not resolved.lower().startswith(("http://", "https://")):
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        urls.append(resolved)
    return urls


def rewrite_image_links(markdown: str, mapping: dict[str, str]) -> str:
    """Replace original image URLs with their Immich embedded URLs."""
    rewritten = markdown or ""
    for source, replacement in (mapping or {}).items():
        if source and replacement and source != replacement:
            rewritten = rewritten.replace(source, replacement)
    return rewritten


def extract_title(markdown: str, fallback: str = "") -> str:
    """The first Markdown heading, or ``fallback`` when there is none."""
    for line in (markdown or "").splitlines():
        match = HEADING_PATTERN.match(line.strip())
        if match and match.group(1).strip():
            return match.group(1).strip()
    return fallback


# Below this many non-heading body characters the article likely came back
# with just its title (JS-heavy pages, paywalls, or extraction failure).
SHORT_BODY_CHARS = 200


def article_body_chars(markdown: str) -> int:
    """Character count of non-heading, non-blank Markdown body lines."""
    count = 0
    for line in (markdown or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("---"):
            continue
        count += len(stripped)
    return count


def _curl_requests():
    from curl_cffi import requests as curl_requests

    return curl_requests


def _html_request_headers() -> dict[str, str]:
    return {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    }


def html_fetch_strategy(url: str) -> str:
    """Which request style to use for this article URL.

    The match is the registrable host or one of its subdomains, so
    ``blog.csdn.net`` follows the ``csdn.net`` rule. Anything not listed
    keeps Chrome impersonation.
    """
    host = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
    for suffix, strategy in _HTML_FETCH_BY_HOST_SUFFIX:
        if host == suffix or host.endswith("." + suffix):
            return strategy
    return HTML_FETCH_CHROME


def fetch_html(url: str, *, timeout_seconds: int = 60) -> str:
    """Download the page HTML for Trafilatura.

    The fragment is dropped first. The request style comes from
    :func:`html_fetch_strategy`: Chrome TLS impersonation by default, a
    normal request for hosts whose WAF rejects that fingerprint.
    """
    target = url.split("#", 1)[0]
    headers = _html_request_headers()
    plain = html_fetch_strategy(target) == HTML_FETCH_PLAIN
    try:
        curl_requests = _curl_requests()
        try:
            response = curl_requests.get(
                target,
                headers=headers,
                timeout=timeout_seconds,
                allow_redirects=True,
                **({} if plain else {"impersonate": CURL_IMPERSONATE}),
            )
        except TypeError:
            response = curl_requests.get(
                target, headers=headers, timeout=timeout_seconds, allow_redirects=True
            )
        if response.status_code >= 400:
            raise RuntimeError(f"Page returned {response.status_code}: {target}")
        html = response.text
        if not (html or "").strip():
            raise RuntimeError(f"Page content is empty: {target}")
        return html
    except ImportError:
        try:
            request = urllib.request.Request(target, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                html = response.read().decode("utf-8", errors="replace")
                if not html.strip():
                    raise RuntimeError(f"Page content is empty: {target}")
                return html
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"Page returned {error.code}: {error.reason}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"Could not reach this page: {error.reason}") from error
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError(f"Article capture failed: {error}") from error
    except RuntimeError:
        raise
    except Exception as error:
        raise RuntimeError(f"Article capture failed: {error}") from error


def _extract_page_title(html: str, url: str = "") -> str:
    try:
        import trafilatura

        extract_metadata = getattr(trafilatura, "extract_metadata", None)
        if extract_metadata is None:
            from trafilatura.metadata import extract_metadata
        try:
            metadata = extract_metadata(html, default_url=url or None)
        except TypeError:
            metadata = extract_metadata(html)
        return (getattr(metadata, "title", None) or "").strip()
    except Exception:
        return ""


def _trafilatura_config():
    """Extractor config tuned for clipping, not corpus harvesting.

    The library default ``MIN_EXTRACTED_SIZE`` of 250 drops short posts and
    falls back to a text-only cleaner that also strips images.
    """
    from trafilatura.settings import use_config

    config = use_config()
    config.set("DEFAULT", "MIN_EXTRACTED_SIZE", "50")
    return config


# Pages that came back as a JavaScript-app shell: the only "content" is the
# <noscript> hint, so saving it as the article body is junk.
JS_SHELL_PATTERNS = (
    re.compile(r"doesn['’]?t work properly without javascript", re.IGNORECASE),
    re.compile(r"(please\s+)?enable\s+javascript", re.IGNORECASE),
    re.compile(r"javascript\s+(is\s+)?(required|disabled|must be enabled)", re.IGNORECASE),
    re.compile(r"you need to enable javascript", re.IGNORECASE),
    re.compile(r"請(啟用|開啟|启用|开启)\s*javascript", re.IGNORECASE),
)
JS_SHELL_MAX_BODY_CHARS = 300


def is_javascript_shell(markdown: str) -> bool:
    """True when extracted Markdown is just an "enable JavaScript" notice."""
    body_lines = [
        line.strip()
        for line in (markdown or "").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    body = "\n".join(body_lines)
    if not body:
        return False
    if not any(pattern.search(body) for pattern in JS_SHELL_PATTERNS):
        return False
    remaining = body
    for pattern in JS_SHELL_PATTERNS:
        remaining = pattern.sub("", remaining)
    return len(body) <= JS_SHELL_MAX_BODY_CHARS or len(remaining.strip()) < 80


JOB_104_PATTERN = re.compile(
    r"^https?://(?:www\.|m\.)?104\.com\.tw/job/([A-Za-z0-9]+)", re.IGNORECASE
)


def job_104_id(url: str) -> str:
    """The 104 job id in ``url`` (``https://www.104.com.tw/job/<id>``), or ""."""
    match = JOB_104_PATTERN.match((url or "").strip())
    return match.group(1) if match else ""


def _join_descriptions(items: Any) -> str:
    values: list[str] = []
    for item in items or []:
        if isinstance(item, dict):
            value = item.get("description") or item.get("language") or ""
        else:
            value = str(item or "")
        value = str(value).strip()
        if value:
            values.append(value)
    return "、".join(values)


def job_104_markdown(payload: dict, *, job_id: str = "") -> str:
    """Render a 104 ``/api/jobs/<id>`` JSON response as Markdown."""
    data = (payload or {}).get("data") or {}
    if not isinstance(data, dict) or not data:
        raise RuntimeError("104 job API returned no job data.")
    header = data.get("header") or {}
    detail = data.get("jobDetail") or {}
    condition = data.get("condition") or {}
    welfare = data.get("welfare") or {}

    job_name = str(header.get("jobName") or "").strip()
    cust_name = str(header.get("custName") or "").strip()
    if not job_name:
        raise RuntimeError("104 job API returned no job title.")
    title = f"{job_name} – {cust_name}" if cust_name else job_name
    lines: list[str] = [f"# {title}", ""]

    def add_field(label: str, value: Any) -> None:
        text = str(value or "").strip()
        if text:
            lines.append(f"- {label}：{text}")

    add_field("公司", cust_name)
    add_field("職缺連結", f"https://www.104.com.tw/job/{job_id}" if job_id else "")
    add_field("更新日期", header.get("appearDate"))
    add_field("職務類別", _join_descriptions(detail.get("jobCategory")))
    add_field("工作待遇", detail.get("salary"))
    location = "".join(
        str(detail.get(key) or "").strip() for key in ("addressRegion", "addressDetail")
    )
    add_field("上班地點", location)
    add_field("地標", detail.get("landmark"))
    add_field("管理責任", detail.get("manageResp"))
    add_field("出差外派", detail.get("businessTrip"))
    add_field("休假制度", detail.get("vacationPolicy"))
    add_field("可上班日", detail.get("startWorkingDay"))
    add_field("需求人數", detail.get("needEmp"))
    lines.append("")

    description = str(detail.get("jobDescription") or "").strip()
    if description:
        lines.extend(["## 工作內容", "", description, ""])

    condition_lines: list[str] = []

    def add_condition(label: str, value: Any) -> None:
        text = str(value or "").strip()
        if text:
            condition_lines.append(f"- {label}：{text}")

    add_condition("工作經歷", condition.get("workExp"))
    add_condition("學歷要求", condition.get("edu"))
    add_condition("科系要求", _join_descriptions(condition.get("major")))
    languages: list[str] = []
    for item in condition.get("language") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("language") or "").strip()
        ability = item.get("ability") or {}
        levels = "、".join(
            f"{label}{ability.get(key)}"
            for key, label in (("listening", "聽"), ("speaking", "說"), ("reading", "讀"), ("writing", "寫"))
            if isinstance(ability, dict) and ability.get(key)
        )
        if name:
            languages.append(f"{name}（{levels}）" if levels else name)
    add_condition("語文條件", "；".join(languages))
    add_condition("擅長工具", _join_descriptions(condition.get("specialty")))
    add_condition("工作技能", _join_descriptions(condition.get("skill")))
    add_condition("具備證照", _join_descriptions(condition.get("certificate")))
    other = str(condition.get("other") or "").strip()
    if condition_lines or other:
        lines.extend(["## 條件要求", ""])
        lines.extend(condition_lines)
        if other:
            if condition_lines:
                lines.append("")
            lines.append(other)
        lines.append("")

    welfare_text = str(welfare.get("welfare") or "").strip() if isinstance(welfare, dict) else ""
    welfare_tags = _join_descriptions(welfare.get("tag")) if isinstance(welfare, dict) else ""
    if welfare_text or welfare_tags:
        lines.extend(["## 福利制度", ""])
        if welfare_tags:
            lines.extend([welfare_tags, ""])
        if welfare_text:
            lines.extend([welfare_text, ""])

    return "\n".join(lines).strip() + "\n"


def _fetch_104_job(job_id: str, *, timeout_seconds: int = 60) -> str:
    """Fetch a 104 job through its public JSON API and render Markdown.

    The job page is a Vue SPA whose server HTML is only a noscript shell.
    Plain urllib works; curl_cffi Chrome impersonation gets a 403 here.
    """
    import json

    api_url = f"https://www.104.com.tw/api/jobs/{urllib.parse.quote(job_id)}"
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Referer": f"https://www.104.com.tw/job/{job_id}",
    }
    try:
        request = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise RuntimeError(f"104 job API returned {status} for job {job_id}.")
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as error:
        raise RuntimeError(
            f"104 job API returned {error.code} for job {job_id}; the job may be closed or removed."
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Could not reach 104 job API: {error.reason}") from error
    except ValueError as error:
        raise RuntimeError(f"104 job API returned invalid JSON for job {job_id}.") from error
    if not isinstance(payload, dict):
        raise RuntimeError(f"104 job API returned unexpected data for job {job_id}.")
    return job_104_markdown(payload, job_id=job_id)


SALE_591_API = "https://bff-house.591.com.tw/v1/touch/sale/detail"
SALE_591_PATTERN = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)*591\.com\.tw/home/house/detail/2/(\d+)(?:\.html)?(?:\?[^#]*)?(?:#.*)?$",
    re.IGNORECASE,
)
_SALE_591_EMPTY_VALUES = {"-", "—", "－"}


def sale_591_id(url: str) -> str:
    """The 591 sale id in ``url`` (``.../home/house/detail/2/<id>``), or ""."""
    match = SALE_591_PATTERN.match((url or "").strip())
    return match.group(1) if match else ""


def _sale_591_text(value: Any) -> str:
    text = str(value or "").strip()
    if text in _SALE_591_EMPTY_VALUES:
        return ""
    return text


def _sale_591_pairs(items: Any) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = _sale_591_text(item.get("name"))
        value = _sale_591_text(item.get("value"))
        if name and value:
            pairs.append((name, value))
    return pairs


def _sale_591_photo_urls(data: dict) -> list[str]:
    """Large photo URLs from ``photoinfo``, including floor plans.

    Video and VR slots have no ``photo`` URL and are skipped.
    """
    urls: list[str] = []
    seen: set[str] = set()
    for item in data.get("photoinfo") or []:
        if not isinstance(item, dict):
            continue
        photo = str(item.get("photo") or "").strip()
        if not photo.lower().startswith(("http://", "https://")) or photo in seen:
            continue
        seen.add(photo)
        urls.append(photo)
    return urls


def sale_591_markdown(payload: dict, *, house_id: str = "") -> str:
    """Render a 591 sale-detail JSON response as Markdown."""
    if not isinstance(payload, dict) or payload.get("status") not in (1, "1"):
        message = _sale_591_text(payload.get("msg")) if isinstance(payload, dict) else ""
        detail = f" ({message})" if message else ""
        status = payload.get("status") if isinstance(payload, dict) else None
        raise RuntimeError(
            f"591 sale API returned status {status} for listing {house_id}{detail}."
        )
    data = payload.get("data") or {}
    if not isinstance(data, dict) or not data:
        raise RuntimeError(f"591 sale API returned no listing data for listing {house_id}.")

    title = _sale_591_text(data.get("title"))
    if not title:
        raise RuntimeError(f"591 sale API returned no listing title for listing {house_id}.")

    lines: list[str] = [f"# {title}", ""]

    def add_field(label: str, value: Any) -> None:
        text = _sale_591_text(value)
        if text:
            lines.append(f"- {label}：{text}")

    add_field("售價", data.get("price"))
    add_field("單價", data.get("unitprice"))
    location = "".join(
        _sale_591_text(data.get(key)) for key in ("region", "section", "street")
    )
    add_field("地區", location)
    add_field("社區", data.get("casesname") or data.get("community"))
    add_field("格局", data.get("layout"))
    add_field("樓層", data.get("floor"))
    add_field("屋齡", data.get("age"))
    add_field("型態", data.get("shape"))
    add_field("裝潢", data.get("fitment"))
    add_field("管理費", data.get("managefee"))
    add_field("車位", data.get("parking_new") or data.get("parking"))
    add_field("法定用途", data.get("purpose"))
    add_field("公設比", data.get("ratioRate"))

    linkman = _sale_591_text(data.get("linkman"))
    identity = _sale_591_text(data.get("identity"))
    if linkman and identity:
        linkman = f"{linkman}（{identity}）"
    add_field("仲介", linkman)
    company = _sale_591_text(data.get("company_name"))
    branch = _sale_591_text(data.get("sub_company_name"))
    if company and branch:
        company = f"{company} {branch}"
    elif branch:
        company = branch
    add_field("公司", company)
    brokerage = _sale_591_text(data.get("econ_name"))
    if brokerage and brokerage != _sale_591_text(data.get("company_name")):
        add_field("經紀業", brokerage)
    add_field("電話", data.get("mobile"))
    if house_id:
        add_field(
            "物件連結",
            f"https://sale.591.com.tw/home/house/detail/2/{house_id}.html",
        )
    lines.append("")

    rows = _sale_591_pairs(data.get("info")) + _sale_591_pairs(data.get("area_intro_arr"))
    if rows:
        lines.extend(["## 房屋資料", ""])
        for name, value in rows:
            lines.append(f"- {name}：{value}")
        lines.append("")

    remark = _sale_591_text(data.get("remark"))
    if remark:
        lines.extend(["## 屋況特色", "", remark, ""])

    photo_urls = _sale_591_photo_urls(data)
    if photo_urls:
        lines.extend(["## 照片", ""])
        lines.extend(f"![]({photo_url})" for photo_url in photo_urls)
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def _fetch_591_sale(house_id: str, *, timeout_seconds: int = 60) -> str:
    """Fetch a 591 sale listing through its public JSON API and render Markdown.

    The sale page is a Vue SPA. Title, price, and the photo gallery are not
    in the server HTML, so Trafilatura only recovers fragments of the remark.
    """
    import json

    query = urllib.parse.urlencode(
        [
            ("id", f"S{house_id}"),
            ("is_business", "0"),
            ("device_id", "airtype"),
            ("__v__", "1"),
            ("region_id", "1"),
            ("device", "touch"),
        ]
    )
    api_url = f"{SALE_591_API}?{query}"
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept": "application/json",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Referer": f"https://sale.591.com.tw/home/house/detail/2/{house_id}.html",
        "Origin": "https://sale.591.com.tw",
    }
    try:
        request = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise RuntimeError(f"591 sale API returned {status} for listing {house_id}.")
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as error:
        raise RuntimeError(
            f"591 sale API returned {error.code} for listing {house_id}; the listing may be closed or removed."
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Could not reach 591 sale API: {error.reason}") from error
    except ValueError as error:
        raise RuntimeError(f"591 sale API returned invalid JSON for listing {house_id}.") from error
    if not isinstance(payload, dict):
        raise RuntimeError(f"591 sale API returned unexpected data for listing {house_id}.")
    return sale_591_markdown(payload, house_id=house_id)


# --------------------------------------------------------------------------- #
# X (Twitter) posts                                                            #
# --------------------------------------------------------------------------- #

# x.com / twitter.com status URLs. Query strings and fragments are ignored, and
# /photo/N, /video/N suffixes are allowed.
X_STATUS_PATTERN = re.compile(
    r"^https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/"
    r"(?:i/web/status/|[A-Za-z0-9_]{1,20}/status/)(\d+)"
    r"(?:/(?:photo|video)/\d+)?/?(?:[?#].*)?$",
    re.IGNORECASE,
)
X_TITLE_MAX_CHARS = 80


class XPostError(RuntimeError):
    """Raised when an X post cannot be fetched through yt-dlp guest access."""


def x_status_id(url: str) -> str:
    """The status id in an X/Twitter post ``url``, or ""."""
    match = X_STATUS_PATTERN.match((url or "").strip())
    return match.group(1) if match else ""


class _QuietYtdlpLogger:
    def debug(self, _msg: str) -> None:
        pass

    info = warning = error = debug


def _fetch_x_tweet_json(tweet_id: str, *, timeout_seconds: int = 60) -> dict:
    """Raw ``TweetResultByRestId`` GraphQL JSON for ``tweet_id`` via yt-dlp.

    yt-dlp's Twitter extractor talks to X's own GraphQL API with a guest token
    (no login, no cookies). Its public info dict drops the long-form
    ``note_tweet`` text, so the extractor's own GraphQL call is invoked directly
    and its unconverted response returned. This avoids ``--write-pages`` temp
    files and subclass monkeypatching; ``_call_graphql_api`` is semi-private, so
    a yt-dlp update that renames it surfaces as a clear XPostError.
    """
    try:
        import yt_dlp
        from yt_dlp.extractor.twitter import TwitterIE
    except ImportError as error:
        raise XPostError(
            "The X post could not be fetched via yt-dlp guest access: yt-dlp is not installed."
        ) from error
    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": timeout_seconds,
        "logger": _QuietYtdlpLogger(),
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            extractor = TwitterIE(ydl)
            call = getattr(extractor, "_call_graphql_api", None)
            endpoint = getattr(TwitterIE, "_GRAPHQL_ENDPOINT", "")
            if not callable(call) or not endpoint:
                raise XPostError(
                    "The X post could not be fetched via yt-dlp guest access: this yt-dlp version "
                    f"({getattr(yt_dlp, '__version__', '?')}) no longer exposes the Twitter GraphQL call."
                )
            data = call(endpoint, tweet_id)
    except XPostError:
        raise
    except Exception as error:  # noqa: BLE001 - yt-dlp raises many error types
        reason = " ".join(str(error).replace("ERROR: ", "").split()) or type(error).__name__
        raise XPostError(
            f"The X post {tweet_id} could not be fetched via yt-dlp guest access: {reason}"
        ) from error
    if not isinstance(data, dict) or not data:
        raise XPostError(
            f"The X post {tweet_id} could not be fetched via yt-dlp guest access: X returned no tweet data."
        )
    return data


def _x_unwrap(result: Any) -> dict:
    if not isinstance(result, dict):
        return {}
    if result.get("__typename") == "TweetWithVisibilityResults" and isinstance(result.get("tweet"), dict):
        return result["tweet"]
    return result


def _x_user(result: dict) -> tuple[str, str]:
    user = ((result.get("core") or {}).get("user_results") or {}).get("result") or {}
    legacy = user.get("legacy") or {}
    core = user.get("core") or {}
    name = html.unescape(str(legacy.get("name") or core.get("name") or "")).strip()
    handle = str(legacy.get("screen_name") or core.get("screen_name") or "").strip()
    return name, handle


def _x_note(result: dict) -> dict:
    note = ((result.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {}
    return note if isinstance(note, dict) else {}


def _x_text_and_urls(result: dict) -> tuple[str, list[dict]]:
    """Full post text (long-form note_tweet when present) and its URL entities."""
    import html as html_module

    legacy = result.get("legacy") or {}
    note = _x_note(result)
    if str(note.get("text") or "").strip():
        text = str(note.get("text"))
        urls = list((note.get("entity_set") or {}).get("urls") or [])
        urls += list((legacy.get("entities") or {}).get("urls") or [])
    else:
        text = str(legacy.get("full_text") or legacy.get("text") or "")
        urls = list((legacy.get("entities") or {}).get("urls") or [])
    return html_module.unescape(text).replace("\r\n", "\n"), [u for u in urls if isinstance(u, dict)]


def _x_media(result: dict) -> list[dict]:
    legacy = result.get("legacy") or {}
    media = (legacy.get("extended_entities") or {}).get("media") or (legacy.get("entities") or {}).get("media") or []
    return [m for m in media if isinstance(m, dict)]


def _x_expand_text(text: str, urls: list[dict], media: list[dict]) -> tuple[str, int]:
    """Expand t.co links and drop trailing media t.co links. Returns (text, expanded count)."""
    media_links = {str(m.get("url") or "") for m in media if m.get("url")}
    text = text.rstrip()
    # Legacy short posts end with the media t.co link; note text may end with "…".
    # Only the final link is examined each round, so a content link just
    # before the media link is kept (and expanded below).
    trailing = re.compile(r"\s*(https?://t\.co/\w+)\s*…?\s*$")
    while True:
        match = trailing.search(text)
        if not match or match.group(1) not in media_links:
            break
        text = text[: match.start()].rstrip()
    expanded = 0
    for item in urls:
        short = str(item.get("url") or "")
        target = str(item.get("expanded_url") or "").strip()
        if short and target and short in text and short not in media_links:
            count = text.count(short)
            text = text.replace(short, target)
            expanded += count
    return text.strip(), expanded


def _x_date(result: dict) -> str:
    from datetime import timedelta

    raw = str((result.get("legacy") or {}).get("created_at") or "")
    try:
        stamp = datetime.strptime(raw, "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return raw
    return stamp.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M (UTC+8)")


def _x_quote_block(result: dict) -> str:
    quoted = _x_unwrap((result.get("quoted_status_result") or {}).get("result"))
    if not quoted or not quoted.get("legacy"):
        return ""
    text, urls = _x_text_and_urls(quoted)
    text, _ = _x_expand_text(text, urls, _x_media(quoted))
    if not text:
        return ""
    name, handle = _x_user(quoted)
    who = " ".join(part for part in (name, f"(@{handle})" if handle else "") if part)
    head = f"> Quoted post from {who}:" if who else "> Quoted post:"
    body = "\n".join(f"> {line}" if line else ">" for line in text.split("\n"))
    return f"{head}\n>\n{body}"


def x_post_markdown(payload: dict, *, tweet_id: str = "") -> str:
    """Render a ``TweetResultByRestId`` GraphQL response as Markdown."""
    result = _x_unwrap(((payload or {}).get("tweetResult") or {}).get("result"))
    typename = str(result.get("__typename") or "")
    if "tombstone" in result:
        cause = str(((result.get("tombstone") or {}).get("text") or {}).get("text") or "").strip()
        raise XPostError(
            f"The X post {tweet_id} could not be fetched via yt-dlp guest access: "
            f"X says: {cause or 'this post is unavailable'}"
        )
    if typename == "TweetUnavailable" or not result:
        reason = str(result.get("reason") or "").strip()
        raise XPostError(
            f"The X post {tweet_id} could not be fetched via yt-dlp guest access: "
            f"{reason or 'X returned no tweet data'} (the post may be deleted, protected, or login-only)."
        )
    # A retweet URL resolves to the retweet wrapper; show the original post.
    retweeted = _x_unwrap(((result.get("legacy") or {}).get("retweeted_status_result") or {}).get("result"))
    if retweeted.get("legacy"):
        result = retweeted

    text, urls = _x_text_and_urls(result)
    media = _x_media(result)
    text, _expanded = _x_expand_text(text, urls, media)
    name, handle = _x_user(result)
    status_id = str(result.get("rest_id") or (result.get("legacy") or {}).get("id_str") or tweet_id)
    post_url = f"https://x.com/{handle or 'i'}/status/{status_id}"

    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if len(first_line) > X_TITLE_MAX_CHARS:
        first_line = first_line[:X_TITLE_MAX_CHARS].rstrip() + "…"
    title = first_line or (f"{name or handle} on X" if (name or handle) else f"X post {status_id}")
    if not text and not media:
        raise XPostError(
            f"The X post {tweet_id} could not be fetched via yt-dlp guest access: the post has no text or media."
        )

    lines: list[str] = [f"# {title}", ""]
    author = " ".join(part for part in (name, f"(@{handle})" if handle else "") if part)
    if author:
        lines.append(f"- Author: {author}")
    date = _x_date(result)
    if date:
        lines.append(f"- Posted: {date}")
    lines.append(f"- Post: {post_url}")
    lines.append("")
    if text:
        lines.extend([text, ""])
    quote = _x_quote_block(result)
    if quote:
        lines.extend([quote, ""])
    for item in media:
        kind = str(item.get("type") or "photo")
        image = str(item.get("media_url_https") or item.get("media_url") or "")
        if kind == "photo":
            if image:
                lines.extend([f"![]({image})", ""])
            continue
        label = "GIF" if kind == "animated_gif" else "Video"
        if image:
            lines.extend([f"![{label} thumbnail]({image})", ""])
        link = str(item.get("expanded_url") or "") or post_url
        lines.extend([f"[{label} on X]({link})", ""])
    return "\n".join(lines).strip() + "\n"


def _fetch_x_post(tweet_id: str, *, timeout_seconds: int = 60) -> str:
    payload = _fetch_x_tweet_json(tweet_id, timeout_seconds=timeout_seconds)
    return x_post_markdown(payload, tweet_id=tweet_id)


def html_to_markdown(html: str, *, url: str = "") -> str:
    """Turn page HTML into article Markdown, including images and links."""
    try:
        import trafilatura
    except ImportError as error:
        raise RuntimeError("trafilatura is not installed, so web articles cannot be captured.") from error

    markdown = trafilatura.extract(
        html,
        url=url or None,
        output_format="markdown",
        include_comments=False,
        include_tables=True,
        include_images=True,
        include_links=True,
        with_metadata=False,
        config=_trafilatura_config(),
    )
    if not (markdown or "").strip():
        raise RuntimeError(
            "Could not extract an article from this page. The site may require login, block extraction, or load most of its content dynamically."
        )
    if is_javascript_shell(markdown):
        raise RuntimeError(
            "This page only returned a JavaScript app shell (\"enable JavaScript\" notice), so its content could not be captured without a browser."
        )

    title = _extract_page_title(html, url)
    stripped = markdown.lstrip()
    if title and not stripped.startswith("#"):
        markdown = f"# {title}\n\n{stripped}"
    return markdown.strip() + "\n"


def fetch_markdown(url: str, *, api_key: str = "", timeout_seconds: int = 60) -> str:
    """Fetch ``url`` and convert the article to Markdown with Trafilatura.

    ``api_key`` is ignored. It remains in the signature so older callers keep
    working after the md.genedai.me extractor was replaced. 104 job pages and
    591 sale listings are fetched from their JSON APIs instead of the HTML shell.
    X posts are fetched through yt-dlp's Twitter extractor (X GraphQL, guest access).
    """
    del api_key
    job_id = job_104_id(url)
    if job_id:
        return _fetch_104_job(job_id, timeout_seconds=timeout_seconds)
    house_id = sale_591_id(url)
    if house_id:
        return _fetch_591_sale(house_id, timeout_seconds=timeout_seconds)
    tweet_id = x_status_id(url)
    if tweet_id:
        return _fetch_x_post(tweet_id, timeout_seconds=timeout_seconds)
    html = fetch_html(url, timeout_seconds=timeout_seconds)
    return html_to_markdown(html, url=url)


def _read_capped(chunks, max_bytes: int, url: str) -> bytes:
    buffer = bytearray()
    for chunk in chunks:
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise RuntimeError(
                f"Image exceeds the size limit ({max_bytes // (1024 * 1024)}MB): {url}"
            )
    if not buffer:
        raise RuntimeError(f"Image content is empty: {url}")
    return bytes(buffer)


def download_image(
    url: str,
    *,
    article_url: str = "",
    timeout_seconds: int = 60,
    max_bytes: int = 20 * 1024 * 1024,
) -> tuple[bytes, str]:
    """Download one image; returns ``(data, image_content_type)``.

    The article URL is sent as ``Referer`` so hotlink-protected CDNs keep
    serving the image. The response must be an image (or at least guessable
    as one from the URL); anything else is an error.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "image/*,*/*;q=0.8",
        "Referer": article_url or url,
    }
    try:
        curl_requests = _curl_requests()
        response = curl_requests.get(
            url, headers=headers, timeout=timeout_seconds, stream=True
        )
        if response.status_code >= 400:
            raise RuntimeError(f"Image server returned {response.status_code}: {url}")
        content_type = _clean_content_type(response.headers.get("Content-Type"))
        data = _read_capped(response.iter_content(chunk_size=64 * 1024), max_bytes, url)
    except ImportError:
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                content_type = _clean_content_type(response.headers.get("Content-Type"))
                data = _read_capped(iter(lambda: response.read(64 * 1024), b""), max_bytes, url)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"Image download failed (HTTP {error.code}): {url}") from error
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError(f"Image download failed: {url} ({error})") from error
    except RuntimeError:
        raise
    except Exception as error:
        raise RuntimeError(f"Image download failed: {url} ({error})") from error

    content_type = _ensure_image_content_type(url, content_type)
    return data, content_type


def _clean_content_type(value: Optional[str]) -> str:
    return (value or "").split(";")[0].strip().lower()


def _ensure_image_content_type(url: str, content_type: str) -> str:
    if content_type.startswith("image/"):
        return content_type
    guessed = mimetypes.guess_type(url)[0] or ""
    if guessed.startswith("image/"):
        return guessed
    raise RuntimeError(f"URL is not an image ({content_type or 'unknown type'}): {url}")


def image_filename(index: int, content_type: str) -> str:
    extension = (
        IMAGE_EXTENSION_BY_CONTENT_TYPE.get(content_type)
        or mimetypes.guess_extension(content_type)
        or ".img"
    )
    return f"image-{index}{extension}"


def _validated_note_guid(value: str) -> str:
    """The caller's note GUID normalized to canonical UUID form, or a fresh one.

    Every AirType note carries a GUID in its frontmatter and every photo of
    that note is tagged with the same GUID inside Immich, so the web-article
    job and the note-media endpoint share one validation path.
    """
    trimmed = str(value or "").strip()
    if not trimmed:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(trimmed))
    except (ValueError, AttributeError, TypeError) as error:
        raise ValueError("GUID must be a valid UUID.") from error


def store_note_media(
    image_urls: list[str],
    *,
    source_url: str = "",
    guid: str = "",
    title: str = "",
    immich_server_url: str = "",
    immich_api_key: str = "",
    timeout_seconds: int = 60,
    download_max_mb: int = 20,
    create_album: bool = False,
    on_progress: Optional[Callable[[int, str], None]] = None,
) -> dict[str, Any]:
    """Download, upload, tag, and share note photos through Immich.

    This is the shared pipeline behind web-article jobs and the note-media
    endpoint: every image is downloaded, uploaded into the dedicated Immich
    account, tagged with the note GUID, and mapped to a key-gated thumbnail
    URL from one passwordless shared link. Images that fail at any step keep
    their original URL and are reported in ``warnings`` instead of failing
    the whole note. A checksum duplicate is not a failure: Immich returns
    the existing asset id, and this function reuses it for the tag, shared
    link, and rewritten URL.

    Returns ``{"images", "share_url", "album_id", "warnings"}`` where each
    image record is ``{"url", "asset_id", "status", "warning", "embedded_url"}``.
    """
    def progress(percent: int, message: str) -> None:
        if on_progress:
            on_progress(percent, message)

    client = ImmichClient(immich_server_url, immich_api_key, timeout_seconds=timeout_seconds)
    images: list[dict[str, Any]] = []
    warnings: list[str] = []
    if image_urls and not client.configured:
        warnings.append("Immich is not configured (server_url / api_key); keeping original image URLs.")

    total = len(image_urls)
    asset_ids: list[str] = []
    for index, image_url in enumerate(image_urls):
        progress(20 + int(35 * (index / max(total, 1))), f"Processing image {index + 1}/{total}…")
        if not client.configured:
            break
        try:
            data, content_type = download_image(
                image_url,
                article_url=source_url,
                timeout_seconds=timeout_seconds,
                max_bytes=download_max_mb * 1024 * 1024,
            )
            uploaded = client.upload_asset(
                data=data,
                filename=image_filename(index, content_type),
                content_type=content_type,
                device_asset_id=f"{guid}-{index}-{hashlib.sha1(data).hexdigest()[:12]}",
                file_created_at=_now(),
            )
            asset_ids.append(uploaded["id"])
            # A checksum hit still returns the existing asset id. Reuse that
            # id for tagging, the note's shared link, and Markdown rewrite —
            # do not fall back to the original CDN URL.
            record = {
                "url": image_url,
                "asset_id": uploaded["id"],
                "status": "uploaded",
                "warning": "",
                "duplicate": bool(uploaded.get("duplicate")),
            }
        except Exception as error:
            warnings.append(f"Image upload failed, keeping original URL: {image_url} ({error})")
            record = {"url": image_url, "asset_id": "", "status": "remote", "warning": str(error)}
        images.append(record)

    progress(60, "Creating GUID tag and share link…")
    share_url = ""
    album_id = ""
    mapping: dict[str, str] = {}
    if asset_ids:
        try:
            tag_id = client.ensure_tag(guid)
            client.tag_assets(tag_id, asset_ids)
            link = client.create_shared_link(asset_ids, description=title or source_url)
            share_url = link["share_url"]
            for record in images:
                if record.get("asset_id"):
                    mapping[record["url"]] = client.asset_thumbnail_url(record["asset_id"], link["key"])
            if create_album and title:
                album_id = client.create_album(title, asset_ids)
        except ImmichError as error:
            warnings.append(f"Immich tag or share link failed: {error}")

    for record in images:
        embedded = mapping.get(record.get("url"))
        if embedded:
            record["embedded_url"] = embedded

    return {"images": images, "share_url": share_url, "album_id": album_id, "warnings": warnings}


# --------------------------------------------------------------------------- #
# Job store                                                                    #
# --------------------------------------------------------------------------- #

MAX_STORED_JOBS = 50
_job_lock = threading.RLock()
_jobs: dict[str, dict[str, Any]] = {}
_executor: Optional[ThreadPoolExecutor] = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _job_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="web-article")
        return _executor


def shutdown_jobs() -> None:
    """Stop worker threads; called from the FastAPI shutdown event."""
    global _executor
    with _job_lock:
        if _executor is not None:
            _executor.shutdown(wait=False, cancel_futures=True)
            _executor = None


def job_payload(job_id: str) -> Optional[dict[str, Any]]:
    """A JSON-safe snapshot of one job, or None when it is unknown."""
    with _job_lock:
        job = _jobs.get(job_id)
        if not job:
            return None
        payload = dict(job)
        payload["images"] = [dict(item) for item in job.get("images", [])]
        payload["warnings"] = list(job.get("warnings", []))
        return payload


def start_job(
    url: str,
    *,
    guid: str = "",
    web_to_markdown_api_key: str = "",
    timeout_seconds: int = 60,
    download_max_mb: int = 20,
    immich_server_url: str = "",
    immich_api_key: str = "",
    create_album: bool = False,
) -> dict[str, Any]:
    """Validate the URL, register a queued job, and hand it to the executor.

    The note GUID is UUID v5 of the canonical source URL so recapturing the
    same page reuses the Immich tag. A caller-supplied ``guid`` is ignored
    when the URL can be canonicalized.
    """
    url = str(url or "").strip()
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        parsed = None
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must start with http:// or https://.")
    source = known_sources.match_known_source(url)
    if source:
        raise KnownSourceError(known_sources.known_source_hint(url))
    blocked_reason = blocked_host_reason(url)
    if blocked_reason:
        raise ValueError(blocked_reason)

    note_guid = note_guid_for_source(url)
    job_id = f"web-{uuid.uuid4().hex[:12]}"
    job: dict[str, Any] = {
        "job_id": job_id,
        "url": url,
        "status": "queued",
        "progress": 0,
        "message": "Queued",
        "guid": note_guid,
        "title": "",
        "markdown": "",
        "images": [],
        "share_url": "",
        "album_id": "",
        "warnings": [],
        "error": "",
        "created_at": _now(),
        "updated_at": _now(),
    }
    with _job_lock:
        _jobs[job_id] = job
        while len(_jobs) > MAX_STORED_JOBS:
            _jobs.pop(next(iter(_jobs)))
    options = {
        "guid": note_guid,
        "web_to_markdown_api_key": web_to_markdown_api_key,
        "timeout_seconds": timeout_seconds,
        "download_max_mb": download_max_mb,
        "immich_server_url": immich_server_url,
        "immich_api_key": immich_api_key,
        "create_album": create_album,
    }
    _get_executor().submit(_run_job, job_id, url, options)
    return job_payload(job_id)


# --------------------------------------------------------------------------- #
# Job runner                                                                   #
# --------------------------------------------------------------------------- #

def _run_job(job_id: str, url: str, options: dict[str, Any]) -> None:
    def update(**changes: Any) -> None:
        with _job_lock:
            stored = _jobs.get(job_id)
            if stored:
                stored.update(changes)
                stored["updated_at"] = _now()

    def progress(percent: int, message: str) -> None:
        update(progress=percent, message=message)

    try:
        progress(5, "Capturing article…")
        markdown = fetch_markdown(
            url,
            timeout_seconds=options["timeout_seconds"],
        )
        guid = options["guid"]
        title = extract_title(markdown)
        update(guid=guid, title=title)
        progress(20, "Article captured")

        warnings: list[str] = []
        body_chars = article_body_chars(markdown)
        if body_chars < SHORT_BODY_CHARS:
            warnings.append(
                f"Captured very little body text ({body_chars} characters, mostly the title). "
                "This site may load content dynamically, require login, or block extraction."
            )

        image_urls = extract_image_urls(markdown, base_url=url)
        media = store_note_media(
            image_urls,
            source_url=url,
            guid=guid,
            title=title,
            immich_server_url=options["immich_server_url"],
            immich_api_key=options["immich_api_key"],
            timeout_seconds=options["timeout_seconds"],
            download_max_mb=options["download_max_mb"],
            create_album=bool(options.get("create_album")),
            on_progress=progress,
        )
        warnings.extend(media["warnings"])
        update(share_url=media["share_url"], album_id=media["album_id"])
        with _job_lock:
            stored = _jobs.get(job_id)
            if stored:
                stored["images"] = [dict(item) for item in media["images"]]

        progress(85, "Rewriting image links in the note…")
        mapping = {
            record["url"]: record["embedded_url"]
            for record in media["images"]
            if record.get("embedded_url")
        }
        final_markdown = rewrite_image_links(markdown, mapping)
        update(status="completed", progress=100, message="Completed", markdown=final_markdown, warnings=warnings)
    except Exception as error:
        update(status="error", message="Failed", error=str(error))