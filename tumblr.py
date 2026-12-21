"""Tumblr API v2 client — OAuth 2.0 authentication, token refresh, and NPF posting.

FeedEcho connects to Tumblr via OAuth 2.0 (Authorization Code flow with the
``basic write offline_access`` scopes). Unlike Mastodon's per-instance dynamic
registration, Tumblr requires a registered developer application
(``FEEDECHO_TUMBLR_CLIENT_ID`` and ``FEEDECHO_TUMBLR_CLIENT_SECRET``) with a
redirect URI pointing to ``/oauth/tumblr/callback``.

One OAuth authorization discovers every blog the user owns via
``GET /v2/user/info`` and stores one ``tumblr_accounts`` row per blog (keyed
by the immutable ``t:...`` blog UUID so blog renames and custom domains never
break delivery). Tumblr access tokens expire after ~42 minutes, so FeedEcho
proactively refreshes them before expiry and reactively retries once on 401,
persisting rotated refresh tokens across all sibling blogs owned by the same
Tumblr user.

Posting uses Tumblr's Neue Post Format (NPF) via
``POST /v2/blog/{blog-uuid}/posts``:

- Plain templates become NPF text blocks split by paragraph, with bare
  ``http(s)://`` URLs auto-linked via NPF ``link`` formatting spans.
- Templates using ``{{ content_html }}`` convert sanitized HTML into NPF
  blocks (headings, blockquotes, bullet/numbered lists, paragraphs) with
  inline ``bold``, ``italic``, ``strikethrough``, and ``link`` formatting.
- Image attachments (up to 4) upload via ``multipart/form-data`` with
  ``alt_text``.
- Post state (``published``, ``draft``, ``queue``, ``private``), comma-
  separated tags, and ``source_url`` attribution are supported per echo.

Security:

- Fixed hosts ``https://www.tumblr.com`` and ``https://api.tumblr.com`` — no
  user-supplied base URL, so no new SSRF surface. All calls use
  ``pinned_request`` with ``DEFAULT_REQUEST_TIMEOUT`` and never follow
  redirects.
- Access tokens, refresh tokens, and client secrets are never logged, never
  rendered in HTML, and never interpolated into error messages.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urlencode

import httpx

import oauth
import settings
from database import as_utc_naive
from feed_parser import SSRFError, pinned_request
from utils import (
    DEFAULT_REQUEST_TIMEOUT,
    DestinationAuthError,
    DestinationError,
    DestinationNotFoundError,
    DestinationRateLimitError,
    parse_retry_after,
)

logger = logging.getLogger(__name__)

AUTHORIZE_URL = "https://www.tumblr.com/oauth2/authorize"
TOKEN_URL = "https://api.tumblr.com/v2/oauth2/token"
API_BASE = "https://api.tumblr.com/v2"

SCOPES = "basic write offline_access"
OAUTH_STATE_PROVIDER = "tumblr"

REQUEST_TIMEOUT = DEFAULT_REQUEST_TIMEOUT
DEFAULT_TOKEN_TTL_SECONDS = 2520
TOKEN_REFRESH_SKEW_SECONDS = 120

VALID_STATES = ("published", "draft", "queue", "private")

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 10_000_000
TUMBLR_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
_MIME_TO_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}

MAX_TAGS = 30
MAX_TAG_CHARS = 140
MAX_ALT_CHARS = 1000

_URL_RE = re.compile(r"https?://[^\s<>\"'()]+")
_TRAILING_PUNCT = ".,!?;:)]}>'\""


class TumblrError(DestinationError):
    """Base error for Tumblr API interactions (transient unless subclassed)."""


class TumblrRateLimitError(TumblrError, DestinationRateLimitError):
    """429 or daily post limit (403 code 8023). Transient."""

    def __init__(self, retry_after: float | None = None, detail: str = ""):
        self.retry_after = retry_after
        msg = detail or "Tumblr rate limit hit"
        if retry_after is not None:
            msg += f" (retry after {retry_after:.0f}s)"
        super().__init__(msg)


class TumblrAuthError(TumblrError, DestinationAuthError):
    """401/403 token rejected, expired without refresh, or refresh revoked."""


class TumblrNotFoundError(TumblrError, DestinationNotFoundError):
    """404 — blog no longer exists or is inaccessible."""


class TumblrRejectedError(TumblrError):
    """400/422 — Tumblr refused the post payload (permanent)."""


def _utc_str(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _compute_expires_at(expires_in) -> str:
    try:
        ttl = int(expires_in)
    except (TypeError, ValueError):
        ttl = DEFAULT_TOKEN_TTL_SECONDS
    if ttl <= 0:
        ttl = DEFAULT_TOKEN_TTL_SECONDS
    return _utc_str(datetime.now(timezone.utc) + timedelta(seconds=ttl))


def token_needs_refresh(expires_at) -> bool:
    """Return True if the stored access token is expired or within skew window."""
    dt = as_utc_naive(expires_at)
    if dt is None:
        return True
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    return dt <= now_naive + timedelta(seconds=TOKEN_REFRESH_SKEW_SECONDS)


def normalize_state(raw: str) -> str:
    """Validate and normalize a Tumblr post state."""
    value = (raw or "").strip().lower() or "published"
    if value not in VALID_STATES:
        raise ValueError(
            f"Invalid Tumblr post state {raw!r}; choose one of: {', '.join(VALID_STATES)}."
        )
    return value


def parse_tags(raw: str) -> str:
    """Normalize a comma-separated tag list into Tumblr's CSV tags string.

    Strips whitespace and leading '#', deduplicates case-insensitively while
    preserving order, drops empties, and caps count at 30 / length at 140.
    """
    if not raw or not isinstance(raw, str):
        return ""
    tags: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        tag = part.strip().lstrip("#").strip()
        if not tag:
            continue
        tag = tag[:MAX_TAG_CHARS].strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break
    return ",".join(tags)


def _client_credentials() -> tuple[str, str]:
    client_id = getattr(settings, "TUMBLR_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "TUMBLR_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise ValueError(
            "Tumblr OAuth is not configured on this server. "
            "Set FEEDECHO_TUMBLR_CLIENT_ID and FEEDECHO_TUMBLR_CLIENT_SECRET."
        )
    return client_id, client_secret


def _request(method: str, url: str, **kwargs) -> httpx.Response:
    try:
        return pinned_request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
    except (SSRFError, httpx.HTTPError) as exc:
        raise TumblrError(f"Tumblr request failed ({type(exc).__name__})") from None


def _parse_tumblr_error(response) -> tuple[int | None, str]:
    """Extract (first_error_code, concise_message) from a Tumblr JSON body."""
    try:
        body = response.json()
    except ValueError:
        return None, ""
    if not isinstance(body, dict):
        return None, ""
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            code = first.get("code")
            detail = first.get("detail") or first.get("title") or ""
            return (
                int(code) if isinstance(code, int) else None,
                str(detail).strip()[:200],
            )
    err = body.get("error_description") or body.get("error")
    if isinstance(err, str) and err.strip():
        return None, err.strip()[:200]
    meta = body.get("meta")
    if isinstance(meta, dict):
        msg = meta.get("msg")
        if isinstance(msg, str) and msg.strip():
            return None, msg.strip()[:200]
    return None, ""


def _raise_api_error(response, action: str) -> None:
    status = response.status_code
    code, detail = _parse_tumblr_error(response)
    if status == 429:
        raise TumblrRateLimitError(parse_retry_after(response))
    if status == 403 and code == 8023:
        raise TumblrRateLimitError(
            parse_retry_after(response),
            detail="Tumblr daily post limit reached",
        )
    if status in (401, 403):
        raise TumblrAuthError(
            f"Tumblr rejected the authorization (HTTP {status}). Reconnect your Tumblr account."
        )
    if status == 404:
        raise TumblrNotFoundError(
            "Tumblr blog not found or this account can no longer post to it."
        )
    if status in (400, 422):
        suffix = f": {detail}" if detail else ""
        raise TumblrRejectedError(
            f"Tumblr refused the {action} (HTTP {status}){suffix}"
        )
    if 300 <= status < 400:
        raise TumblrError(
            f"Tumblr redirected the {action} (HTTP {status}); redirects are not followed"
        )
    raise TumblrError(f"Tumblr {action} failed (HTTP {status})")


# ── OAuth 2.0 ────────────────────────────────────────────────────────────────


def get_authorize_url(
    session_binding: str,
    redirect_uri: str,
    user_id: int | None = None,
) -> str:
    """Build a session-bound Tumblr OAuth 2.0 authorization URL."""
    if not session_binding:
        raise ValueError("A browser session binding is required")
    if not redirect_uri:
        raise ValueError("A redirect URI is required for Tumblr OAuth")
    client_id, _ = _client_credentials()
    state_token = oauth._sign_state(
        OAUTH_STATE_PROVIDER, session_binding, user_id=user_id
    )
    query = urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "scope": SCOPES,
            "state": state_token,
            "redirect_uri": redirect_uri,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def exchange_code(code: str, redirect_uri: str) -> dict:
    """Exchange a Tumblr OAuth 2.0 authorization code for tokens."""
    client_id, client_secret = _client_credentials()
    resp = _request(
        "POST",
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
        },
    )
    if resp.status_code != 200:
        _raise_api_error(resp, "OAuth token exchange")
    try:
        data = resp.json()
    except ValueError as exc:
        raise TumblrError("Tumblr returned a non-JSON token response") from exc
    if not isinstance(data, dict):
        raise TumblrError("Tumblr returned an invalid token response")
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise TumblrError("Tumblr returned no access token")
    refresh_token = data.get("refresh_token")
    return {
        "access_token": access_token,
        "refresh_token": refresh_token if isinstance(refresh_token, str) else "",
        "expires_at": _compute_expires_at(data.get("expires_in")),
    }


def refresh_access_token(refresh_token: str) -> dict:
    """Refresh a Tumblr OAuth 2.0 access token using its refresh token."""
    if not refresh_token or not refresh_token.strip():
        raise TumblrAuthError(
            "Tumblr account has no refresh token. Reconnect your Tumblr account."
        )
    try:
        client_id, client_secret = _client_credentials()
    except ValueError as exc:
        raise TumblrAuthError(str(exc)) from exc

    resp = _request(
        "POST",
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token.strip(),
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    if resp.status_code == 429:
        raise TumblrRateLimitError(parse_retry_after(resp))
    if resp.status_code in (400, 401, 403):
        raise TumblrAuthError(
            "Tumblr rejected the refresh token. Reconnect your Tumblr account."
        )
    if resp.status_code != 200:
        raise TumblrError(f"Tumblr token refresh failed (HTTP {resp.status_code})")

    try:
        data = resp.json()
    except ValueError as exc:
        raise TumblrError("Tumblr returned a non-JSON token refresh response") from exc
    if not isinstance(data, dict):
        raise TumblrError("Tumblr returned an invalid token refresh response")
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise TumblrError("Tumblr token refresh returned no access token")
    new_refresh = data.get("refresh_token")
    return {
        "access_token": access_token,
        "refresh_token": (
            new_refresh
            if isinstance(new_refresh, str) and new_refresh
            else refresh_token.strip()
        ),
        "expires_at": _compute_expires_at(data.get("expires_in")),
    }


def fetch_user_blogs(access_token: str) -> tuple[str, list[dict]]:
    """Query GET /v2/user/info and return (tumblr_user, blogs).

    Each blog dict contains ``uuid``, ``name``, ``title``, and ``url``.
    """
    resp = _request(
        "GET",
        f"{API_BASE}/user/info",
        headers={"Authorization": f"Bearer {access_token.strip()}"},
    )
    if resp.status_code != 200:
        _raise_api_error(resp, "user info lookup")
    try:
        data = resp.json()
    except ValueError as exc:
        raise TumblrError("Tumblr returned a non-JSON user info response") from exc
    if not isinstance(data, dict):
        raise TumblrError("Tumblr returned an invalid user info response")
    user = (data.get("response") or {}).get("user") if isinstance(data.get("response"), dict) else None
    if not isinstance(user, dict):
        raise TumblrError("Tumblr user info response was missing user data")

    tumblr_user = str(user.get("name") or "").strip()[:100]
    raw_blogs = user.get("blogs")
    if not isinstance(raw_blogs, list):
        raise TumblrError("Tumblr returned no blogs for this account.")

    blogs: list[dict] = []
    seen: set[str] = set()
    for entry in raw_blogs:
        if not isinstance(entry, dict):
            continue
        blog_name = entry.get("name")
        if not isinstance(blog_name, str) or not blog_name.strip():
            continue
        blog_name = blog_name.strip()[:100]
        raw_uuid = entry.get("uuid")
        blog_uuid = (
            raw_uuid.strip()[:120]
            if isinstance(raw_uuid, str) and raw_uuid.strip()
            else blog_name
        )
        if blog_uuid in seen:
            continue
        seen.add(blog_uuid)
        title = entry.get("title")
        display = (
            title.strip()[:100]
            if isinstance(title, str) and title.strip()
            else blog_name
        )
        raw_url = entry.get("url")
        blog_url = (
            raw_url.strip()[:300]
            if isinstance(raw_url, str) and raw_url.strip()
            else f"https://{blog_name}.tumblr.com/"
        )
        blogs.append(
            {
                "uuid": blog_uuid,
                "name": blog_name,
                "title": display,
                "url": blog_url,
            }
        )
    if not blogs:
        raise TumblrError("Tumblr returned no usable blogs for this account.")
    return tumblr_user, blogs


def test_connection(
    access_token: str,
    blog_uuid: str,
    blog_name: str = "",
) -> tuple[bool, str]:
    """Verify the access token works and the target blog is still accessible."""
    try:
        _user, blogs = fetch_user_blogs(access_token)
    except TumblrError as exc:
        return False, str(exc)
    for b in blogs:
        if b["uuid"] == blog_uuid or (blog_name and b["name"] == blog_name):
            return True, f"Tumblr blog is reachable ({b['name']})."
    return (
        False,
        "Tumblr token is valid, but this blog is no longer listed on the account.",
    )


# ── NPF Content Construction ─────────────────────────────────────────────────


def _linkify_plain_text(text: str, existing: list[dict] | None = None) -> list[dict]:
    """Add NPF link formatting spans for bare http(s) URLs not already linked."""
    fmt = list(existing) if existing else []
    linked_ranges = [
        (int(f["start"]), int(f["end"]))
        for f in fmt
        if f.get("type") == "link"
    ]
    for match in _URL_RE.finditer(text):
        url = match.group(0)
        start = match.start()
        end = match.end()
        while url and url[-1] in _TRAILING_PUNCT:
            # Keep balanced closing parenthesis (e.g. Wikipedia URLs)
            if url[-1] == ")" and url.count("(") >= url.count(")"):
                break
            url = url[:-1]
            end -= 1
        if not url or end <= start:
            continue
        if any(not (end <= ls or start >= le) for ls, le in linked_ranges):
            continue
        fmt.append({"start": start, "end": end, "type": "link", "url": url})
        linked_ranges.append((start, end))
    return fmt


def _make_text_block(
    text: str,
    subtype: str | None = None,
    formatting: list[dict] | None = None,
) -> dict | None:
    """Trim whitespace from a text block while adjusting formatting offsets."""
    if not text:
        return None
    leading = len(text) - len(text.lstrip())
    stripped = text.strip()
    if not stripped:
        return None
    max_len = len(stripped)
    adjusted: list[dict] = []
    for span in formatting or []:
        s = max(0, int(span["start"]) - leading)
        e = min(max_len, int(span["end"]) - leading)
        if e <= s:
            continue
        item = {"start": s, "end": e, "type": span["type"]}
        if "url" in span:
            item["url"] = span["url"]
        adjusted.append(item)
    adjusted = _linkify_plain_text(stripped, adjusted)
    block: dict = {"type": "text", "text": stripped}
    if subtype:
        block["subtype"] = subtype
    if adjusted:
        block["formatting"] = adjusted
    return block


class _NPFHTMLParser(HTMLParser):
    """Convert sanitized article HTML into Tumblr NPF text content blocks."""

    _BLOCK_TAGS = {
        "p", "div", "section", "article", "header", "footer", "figure",
        "figcaption", "pre", "table", "tr", "hr",
        "h1", "h2", "h3", "h4", "h5", "h6",
        "blockquote", "ul", "ol", "li",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict] = []
        self._buf: list[str] = []
        self._pos = 0
        self._subtype: str | None = None
        self._fmt: list[dict] = []
        # Active inline style stacks: (type, start_pos, extra_dict)
        self._inline_stack: list[tuple[str, str, int, dict]] = []
        self._list_stack: list[str] = []
        self._in_blockquote = 0

    def _flush(self) -> None:
        if not self._buf:
            self._pos = 0
            self._fmt = []
            self._inline_stack = []
            return
        # Close any unclosed inline spans at the end of this block
        for _tag, ftype, start, extra in reversed(self._inline_stack):
            if self._pos > start:
                span = {"start": start, "end": self._pos, "type": ftype, **extra}
                self._fmt.append(span)
        text = "".join(self._buf)
        block = _make_text_block(text, subtype=self._subtype, formatting=self._fmt)
        if block is not None:
            self.blocks.append(block)
        self._buf = []
        self._pos = 0
        self._fmt = []
        self._inline_stack = []
        self._subtype = "indented" if self._in_blockquote else None

    def _append_text(self, text: str) -> None:
        if not text:
            return
        self._buf.append(text)
        self._pos += len(text)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "br":
            self._append_text("\n")
            return
        if tag == "ul":
            self._flush()
            self._list_stack.append("unordered-list-item")
            return
        if tag == "ol":
            self._flush()
            self._list_stack.append("ordered-list-item")
            return
        if tag == "blockquote":
            self._flush()
            self._in_blockquote += 1
            self._subtype = "indented"
            return
        if tag == "h1":
            self._flush()
            self._subtype = "heading1"
            return
        if tag in ("h2", "h3", "h4", "h5", "h6"):
            self._flush()
            self._subtype = "heading2"
            return
        if tag == "li":
            self._flush()
            self._subtype = (
                self._list_stack[-1]
                if self._list_stack
                else "unordered-list-item"
            )
            return
        if tag in self._BLOCK_TAGS:
            self._flush()
            return

        # Inline styles
        if tag in ("b", "strong"):
            self._inline_stack.append((tag, "bold", self._pos, {}))
        elif tag in ("i", "em"):
            self._inline_stack.append((tag, "italic", self._pos, {}))
        elif tag in ("s", "del", "strike"):
            self._inline_stack.append((tag, "strikethrough", self._pos, {}))
        elif tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                self._inline_stack.append((tag, "link", self._pos, {"url": href}))

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("ul", "ol"):
            self._flush()
            if self._list_stack:
                self._list_stack.pop()
            self._subtype = "indented" if self._in_blockquote else None
            return
        if tag == "blockquote":
            self._flush()
            if self._in_blockquote > 0:
                self._in_blockquote -= 1
            self._subtype = "indented" if self._in_blockquote else None
            return
        if tag in self._BLOCK_TAGS:
            self._flush()
            return

        if tag in ("b", "strong", "i", "em", "s", "del", "strike", "a"):
            for idx in range(len(self._inline_stack) - 1, -1, -1):
                open_tag, ftype, start, extra = self._inline_stack[idx]
                if open_tag == tag:
                    self._inline_stack.pop(idx)
                    if self._pos > start:
                        self._fmt.append(
                            {"start": start, "end": self._pos, "type": ftype, **extra}
                        )
                    break

    def handle_data(self, data):
        if not data:
            return
        # Collapse raw HTML indentation/newlines inside normal paragraphs while
        # preserving single spaces between adjacent inline elements.
        if not self._buf:
            cleaned = re.sub(r"[ \t\r\n]+", " ", data).lstrip()
        else:
            cleaned = re.sub(r"[ \t\r\n]+", " ", data)
        if cleaned:
            self._append_text(cleaned)

    def close(self):
        super().close()
        self._flush()


def build_npf_blocks(content: str, *, rich: bool = False) -> list[dict]:
    """Build Tumblr NPF content blocks from rendered echo text or HTML."""
    text = (content or "").strip()
    if not text:
        return []
    if rich:
        parser = _NPFHTMLParser()
        parser.feed(text)
        parser.close()
        if parser.blocks:
            return parser.blocks
    blocks: list[dict] = []
    for para in re.split(r"\n\s*\n+", text):
        block = _make_text_block(para)
        if block is not None:
            blocks.append(block)
    return blocks


def create_post(
    access_token: str,
    blog_uuid: str,
    content_blocks: list[dict],
    *,
    state: str = "published",
    tags: str = "",
    source_url: str = "",
    media_files: list[tuple[bytes, str, str]] | None = None,
    blog_url: str = "",
) -> dict:
    """Create a Tumblr NPF post via POST /v2/blog/{blog-uuid}/posts.

    ``media_files`` is an optional list of ``(image_bytes, content_type, alt_text)``
    tuples (at most ``MAX_IMAGES``). When present, image NPF blocks are appended
    and uploaded via ``multipart/form-data``.

    Returns ``{"id": str, "post_url": str, "state": str}``.
    """
    state = normalize_state(state)
    blocks = list(content_blocks)
    files_to_send: list[tuple[str, tuple[str, bytes, str]]] = []

    for idx, (img_bytes, mime_type, alt_text) in enumerate((media_files or [])[:MAX_IMAGES]):
        ident = f"img_{idx}"
        ext = _MIME_TO_EXT.get(mime_type, "jpg")
        img_block: dict = {
            "type": "image",
            "media": [{"type": mime_type, "identifier": ident}],
        }
        alt_clean = (alt_text or "").strip()[:MAX_ALT_CHARS]
        if alt_clean:
            img_block["alt_text"] = alt_clean
        blocks.append(img_block)
        files_to_send.append((ident, (f"{ident}.{ext}", img_bytes, mime_type)))

    if not blocks:
        raise TumblrRejectedError("Cannot create an empty Tumblr post.")

    payload: dict = {
        "content": blocks,
        "state": state,
    }
    clean_tags = parse_tags(tags)
    if clean_tags:
        payload["tags"] = clean_tags
    clean_source = (source_url or "").strip()
    if clean_source.startswith(("http://", "https://")):
        payload["source_url"] = clean_source

    url = f"{API_BASE}/blog/{quote(blog_uuid, safe='')}/posts"
    headers = {"Authorization": f"Bearer {access_token.strip()}"}

    if files_to_send:
        multipart = [
            ("json", (None, json.dumps(payload), "application/json")),
            *files_to_send,
        ]
        resp = _request("POST", url, headers=headers, files=multipart)
    else:
        resp = _request("POST", url, headers=headers, json=payload)

    if resp.status_code not in (200, 201):
        _raise_api_error(resp, "post creation")

    try:
        data = resp.json()
    except ValueError:
        data = {}
    body = data.get("response") if isinstance(data, dict) else {}
    if not isinstance(body, dict):
        body = {}

    post_id = str(body.get("id_string") or body.get("id") or "")
    post_url = str(body.get("post_url") or "")
    if not post_url and post_id and blog_url:
        post_url = f"{blog_url.rstrip('/')}/post/{post_id}"

    return {
        "id": post_id,
        "post_url": post_url,
        "state": str(body.get("state") or state),
    }
