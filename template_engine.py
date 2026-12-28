"""Template engine — render feed item data into post content with Jinja2.

Post templates are real, sandboxed Jinja2 templates. Everything the
original regex engine supported keeps working unchanged, plus:

  - Conditionals: {% if summary %}...{% else %}...{% endif %}
  - Filters: {{ title | truncate(120) }}, {{ author | default('Unknown') }},
    {{ some_date | date_short }}, {{ some_date | date_iso }}
  - Full item access: {{ item.title }}, {{ item['link'] }}
  - feed_name for the owning feed

Supported flat variables: {{ title }}, {{ link }}, {{ content_link }},
{{ summary }}, {{ content }}, {{ content_html }} (sanitized article HTML —
renders in webhook bodies and other markup-aware destinations; on Bluesky
it converts to clean text whose article links become clickable facets), {{ author }},
{{ date }}, {{ date_iso }}, {{ date_short }}, {{ tags }}, {{ hashtags }},
{{ categories }}, {{ image_url }}, {{ image_alt }}, {{ feed_name }}.

Date filters accept ISO 8601 or RFC 822 strings (e.g. RSS ``pubDate`` /
``lastBuildDate``) and format them; unparseable input is returned
unchanged.

Templates are sandboxed: attribute access on unsafe objects and method
calls are blocked (use filters instead of methods), and templates cannot
reach the filesystem, imports, or Python builtins.
"""

import re
import unicodedata
from contextvars import ContextVar
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from jinja2 import TemplateSyntaxError, nodes, pass_environment, pass_eval_context
from jinja2.compiler import CodeGenerator
from jinja2.exceptions import SecurityError
from jinja2.filters import (
    do_batch as _jinja_do_batch,
    do_center as _jinja_do_center,
    do_format as _jinja_do_format,
    do_indent as _jinja_do_indent,
    do_slice as _jinja_do_slice,
    do_tojson as _jinja_do_tojson,
    do_wordwrap as _jinja_do_wordwrap,
    make_attrgetter as _jinja_make_attrgetter,
)
from jinja2.sandbox import SandboxedEnvironment

# A post is at most a few KB (Mastodon 500, Bluesky 300, Matrix 32K, email a
# few KB). These caps are deliberately generous for real templates while
# stopping the exponential-blowup DoS: `{{ 'A' * 50000000 }}` renders a 50 MB
# string in ~0.2s, and `{% set a = 'A' * 100000 %}{{ a * 100000 }}` requests
# 10 GB. The multiplication is evaluated before any output cap could catch it,
# so it must be bounded at the operator.
_MAX_REPEAT = 100_000        # max chars/items a single `*`, `+`, `~`, or filter may produce
_MAX_INT_BITS = 1_024        # max combined bit length for integer `*` / `+`
_MAX_RANGE = 100             # max items a single range() call may produce
_MAX_RANGE_ITERATIONS = 500  # max cumulative range() items per render
_MAX_LOOP_ITERATIONS = 500   # max cumulative {% for %} iterations per render
_MAX_LOOP_DEPTH = 2          # max nested {% for %} depth
_MAX_OUTPUT = 1_000_000      # max rendered output chars (backstop)
_MAX_JSON_INDENT = 100       # max indent width for | tojson

# Per-render counters so concurrent requests never share mutable state on
# the global `env` instance.
_render_range_budget: ContextVar[list[int] | None] = ContextVar(
    "_render_range_budget", default=None
)
_render_loop_budget: ContextVar[list[int] | None] = ContextVar(
    "_render_loop_budget", default=None
)

_PRINTF_SPEC_RE = re.compile(
    r"%(?:\([^)]+\))?[#0\- +]*(\*|\d+)?(?:\.(\*|\d+))?[hlL]?([diouxXeEfFgGcrsa%])"
)


def _capped_range(*args):
    """Tightly bounded replacement for Jinja2's global ``range()``.

    Post templates iterate over feed tags and categories rather than large
    numeric ranges, so cap both single-call size and cumulative per-render
    iterations.
    """
    r = range(*args)
    try:
        length = len(r)
    except OverflowError as exc:
        raise SecurityError(
            f"Template range() requested too many items (cap: {_MAX_RANGE})"
        ) from exc
    if length > _MAX_RANGE:
        raise SecurityError(
            f"Template range() requested {length} items, over the "
            f"{_MAX_RANGE}-item cap"
        )
    counter = _render_range_budget.get()
    if counter is not None:
        counter[0] += length
        if counter[0] > _MAX_RANGE_ITERATIONS:
            raise SecurityError(
                f"Template range() exceeded the {_MAX_RANGE_ITERATIONS}-iteration "
                "per-render budget"
            )
    return r


class _CappedIterable:
    """Iterable wrapper that charges each yielded item against ``_render_loop_budget``."""

    def __init__(self, iterable):
        self._iterable = iterable

    def __len__(self):
        return len(self._iterable)

    def __iter__(self):
        counter = _render_loop_budget.get()
        for item in self._iterable:
            if counter is not None:
                counter[0] += 1
                if counter[0] > _MAX_LOOP_ITERATIONS:
                    raise SecurityError(
                        f"Template exceeded the {_MAX_LOOP_ITERATIONS}-iteration "
                        "per-render loop budget"
                    )
            yield item


def _guard_printf(fmt: str, args) -> None:
    """Reject printf-style formatting that would exceed ``_MAX_REPEAT`` before running ``%``."""
    spec_count = 0
    explicit_width_sum = 0
    uses_star = False
    for match in _PRINTF_SPEC_RE.finditer(fmt):
        if match.group(3) == "%":
            continue
        spec_count += 1
        for group in (match.group(1), match.group(2)):
            if group == "*":
                uses_star = True
            elif group is not None:
                val = int(group)
                if val > _MAX_REPEAT:
                    raise SecurityError(
                        f"Template format width/precision {val} exceeds the {_MAX_REPEAT}-char cap"
                    )
                explicit_width_sum += val
    if len(fmt) + explicit_width_sum > _MAX_REPEAT:
        raise SecurityError(
            f"Template format output exceeds the {_MAX_REPEAT}-char cap"
        )
    if uses_star:
        star_candidates = args if isinstance(args, (tuple, list)) else (args,)
        for val in star_candidates:
            if isinstance(val, int) and abs(val) > _MAX_REPEAT:
                raise SecurityError(
                    f"Template dynamic format width exceeds the {_MAX_REPEAT}-char cap"
                )
    if spec_count:
        if isinstance(args, dict):
            arg_vals = args.values()
        elif isinstance(args, tuple):
            arg_vals = args
        else:
            arg_vals = (args,)
        max_arg_len = 0
        for val in arg_vals:
            if isinstance(val, (str, bytes, list, tuple, dict)):
                max_arg_len = max(max_arg_len, len(val))
        if len(fmt) + spec_count * max_arg_len > _MAX_REPEAT:
            raise SecurityError(
                f"Template format output would exceed the {_MAX_REPEAT}-char cap"
            )


def _capped_output_concat(parts) -> str:
    """Bounded ``Environment.concat`` for buffered blocks (e.g. ``{% set %}``)."""
    collected: list[str] = []
    total = 0
    for part in parts:
        total += len(part)
        if total > _MAX_OUTPUT:
            raise SecurityError(
                f"Template output exceeded the {_MAX_OUTPUT}-char cap"
            )
        collected.append(part)
    return "".join(collected)


def _validate_ast(node: nodes.Node, loop_depth: int = 0) -> None:
    """Reject disallowed AST constructs (exponentiation, macros, recursive or deeply nested loops)."""
    if isinstance(node, nodes.Pow):
        raise SecurityError(
            "Template uses `**` exponentiation, which is not allowed"
        )
    if isinstance(node, nodes.Macro):
        raise SecurityError(
            "Template defines a macro, which is not allowed"
        )
    if isinstance(node, nodes.CallBlock):
        raise SecurityError(
            "Template uses a call block, which is not allowed"
        )
    if isinstance(node, nodes.For):
        if node.recursive:
            raise SecurityError(
                "Template uses a recursive loop, which is not allowed"
            )
        loop_depth += 1
        if loop_depth > _MAX_LOOP_DEPTH:
            raise SecurityError(
                f"Template exceeds maximum loop nesting depth of {_MAX_LOOP_DEPTH}"
            )
    for child in node.iter_child_nodes():
        _validate_ast(child, loop_depth)


class CappedCodeGenerator(CodeGenerator):
    """CodeGenerator that bounds ``~`` concatenation and all ``{% for %}`` loops."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._wrapped_for_iters: set[int] = set()

    def visit(self, node, *args, **kwargs):
        node_id = id(node)
        if node_id in self._wrapped_for_iters:
            self._wrapped_for_iters.remove(node_id)
            self.write("environment._capped_iter(")
            super().visit(node, *args, **kwargs)
            self.write(")")
            return
        super().visit(node, *args, **kwargs)

    def visit_Concat(self, node: nodes.Concat, frame) -> None:
        self.write("environment._capped_concat((")
        for arg in node.nodes:
            self.visit(arg, frame)
            self.write(", ")
        self.write("))")

    def visit_For(self, node: nodes.For, frame) -> None:
        self._wrapped_for_iters.add(id(node.iter))
        try:
            super().visit_For(node, frame)
        finally:
            self._wrapped_for_iters.discard(id(node.iter))


class CappedSandbox(SandboxedEnvironment):
    """SandboxedEnvironment that bounds `*`, `**`, `+`, `~`, `%`, loops, and output."""

    code_generator_class = CappedCodeGenerator
    intercepted_binops = frozenset(["*", "**", "+", "%"])
    concat = staticmethod(_capped_output_concat)

    def _parse(self, source, name, filename):
        ast = super()._parse(source, name, filename)
        _validate_ast(ast)
        return ast

    def _capped_concat(self, values) -> str:
        """Bounded runtime implementation of the ``~`` concatenation operator."""
        parts: list[str] = []
        total = 0
        for val in values:
            s = str(val)
            total += len(s)
            if total > _MAX_REPEAT:
                raise SecurityError(
                    f"Template uses `~` to build an oversized string (cap: {_MAX_REPEAT})"
                )
            parts.append(s)
        return "".join(parts)

    def _capped_iter(self, iterable):
        """Wrap any ``{% for %}`` iterable with the per-render iteration budget."""
        return _CappedIterable(iterable)

    def call_binop(self, context, operator, left, right):
        if operator == "**":
            raise SecurityError(
                "Template uses `**` exponentiation, which is not allowed"
            )
        if operator == "*":
            self._guard_repeat(left, right)
        elif operator == "+":
            self._guard_add(left, right)
        elif operator == "%" and isinstance(left, str):
            _guard_printf(left, right)
            result = super().call_binop(context, operator, left, right)
            if isinstance(result, str) and len(result) > _MAX_REPEAT:
                raise SecurityError(
                    f"Template format output exceeded the {_MAX_REPEAT}-char cap"
                )
            return result
        return super().call_binop(context, operator, left, right)

    def _guard_repeat(self, left, right) -> None:
        """Reject oversized `seq * n` and oversized integer multiplication.

        Checked before the operator runs, so the oversized result is never
        allocated. ``n < 0`` and ``n == 0`` produce an empty sequence and are
        safe.
        """
        for seq, n in ((left, right), (right, left)):
            if isinstance(seq, (str, bytes, list, tuple)) and isinstance(n, int):
                if n < 0:
                    return
                if n and len(seq) * n > _MAX_REPEAT:
                    raise SecurityError(
                        "Template uses `*` to build an oversized value "
                        f"({len(seq)} items repeated {n} times)"
                    )
                return
        if isinstance(left, int) and isinstance(right, int):
            if left and right and (left.bit_length() + right.bit_length() > _MAX_INT_BITS):
                raise SecurityError(
                    "Template uses `*` to build an oversized integer"
                )

    def _guard_add(self, left, right) -> None:
        """Reject oversized sequence concatenation via `+` and oversized integer addition."""
        if isinstance(left, (str, bytes, list, tuple)) and isinstance(
            right, (str, bytes, list, tuple)
        ):
            if len(left) + len(right) > _MAX_REPEAT:
                raise SecurityError(
                    "Template uses `+` to build an oversized value "
                    f"({len(left) + len(right)} items, cap: {_MAX_REPEAT})"
                )
            return
        if isinstance(left, int) and isinstance(right, int):
            if max(left.bit_length(), right.bit_length()) >= _MAX_INT_BITS:
                raise SecurityError(
                    "Template uses `+` to build an oversized integer"
                )


def _format_date(date_str: str | None, fmt: str) -> str:
    """Format a date string using the given format string.

    Accepts ISO 8601 (``2024-01-15T09:30:00Z``) and RFC 822
    (``Thu, 31 Dec 2026 00:00:00 +0000``). Unparseable or empty input is
    returned as-is (empty string for falsy values) so templates never
    blow up on odd feed data.
    """
    if not date_str:
        return ""
    if not isinstance(date_str, str):
        date_str = str(date_str)

    dt = None
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        try:
            dt = parsedate_to_datetime(date_str)
        except (ValueError, TypeError, OverflowError):
            dt = None

    if dt is None:
        return date_str
    return dt.strftime(fmt)


def _filter_slug(value) -> str:
    """Jinja filter: make a string safe for use as a filename/URL component.

    ``{{ title | slug }}``: NFKC + lowercase, whitespace and underscores
    become ``-``, punctuation is dropped, runs collapse, leading/trailing
    dashes strip. Unicode letters and numbers are kept (#Attualità stays
    attualità). Empty or non-string input yields "" (never an exception),
    and the result is capped at 255 chars for filesystem segments.
    """
    if not isinstance(value, str) or not value:
        return ""
    text = unicodedata.normalize("NFKC", value).lower()
    out: list[str] = []
    for ch in text:
        if ch.isalnum():
            out.append(ch)
        elif ch == "-" or ch.isspace() or ch == "_":
            out.append("-")
    slug = re.sub(r"-{2,}", "-", "".join(out)).strip("-")
    return slug[:255]


def _filter_date_short(value) -> str:
    """Jinja filter: format a date string as YYYY-MM-DD."""
    return _format_date(value if value is not None else "", "%Y-%m-%d")


def _filter_date_iso(value) -> str:
    """Jinja filter: format a date string as YYYY-MM-DDTHH:MM:SS."""
    return _format_date(value if value is not None else "", "%Y-%m-%dT%H:%M:%S")


@pass_eval_context
def _filter_join(eval_ctx, value, d="", attribute=None) -> str:
    """Bounded replacement for Jinja2's ``join`` filter."""
    if attribute is not None:
        value = map(_jinja_make_attrgetter(eval_ctx.environment, attribute), value)
    sep = str(d)
    sep_len = len(sep)
    parts: list[str] = []
    total = 0
    for item in value:
        s = str(item)
        total += len(s) + (sep_len if parts else 0)
        if total > _MAX_REPEAT:
            raise SecurityError(
                f"Template join filter output exceeds the {_MAX_REPEAT}-char cap"
            )
        parts.append(s)
    return sep.join(parts)


@pass_eval_context
def _filter_replace(eval_ctx, s, old, new, count=None) -> str:
    """Bounded replacement for Jinja2's ``replace`` filter."""
    s_str = str(s)
    old_str = str(old)
    new_str = str(new)
    if count is None:
        count = -1
    if old_str == "":
        insertions = len(s_str) + 1
        if count >= 0:
            insertions = min(insertions, count)
        if len(s_str) + insertions * len(new_str) > _MAX_REPEAT:
            raise SecurityError(
                f"Template replace filter output exceeds the {_MAX_REPEAT}-char cap"
            )
    elif len(new_str) > len(old_str):
        occ = s_str.count(old_str)
        if count >= 0:
            occ = min(occ, count)
        if len(s_str) + occ * (len(new_str) - len(old_str)) > _MAX_REPEAT:
            raise SecurityError(
                f"Template replace filter output exceeds the {_MAX_REPEAT}-char cap"
            )
    return s_str.replace(old_str, new_str, count)


def _filter_center(value, width=80) -> str:
    """Bounded replacement for Jinja2's ``center`` filter."""
    if isinstance(width, int) and width > _MAX_REPEAT:
        raise SecurityError(
            f"Template center filter width {width} exceeds the {_MAX_REPEAT}-char cap"
        )
    return _jinja_do_center(value, width)


def _filter_indent(s, width=4, first=False, blank=False) -> str:
    """Bounded replacement for Jinja2's ``indent`` filter."""
    if isinstance(width, int):
        if width > _MAX_REPEAT:
            raise SecurityError(
                f"Template indent filter width {width} exceeds the {_MAX_REPEAT}-char cap"
            )
        indent_len = max(width, 0)
    elif isinstance(width, str):
        indent_len = len(width)
    else:
        indent_len = 0
    s_str = str(s)
    line_count = s_str.count("\n") + 1
    if len(s_str) + line_count * indent_len > _MAX_REPEAT:
        raise SecurityError(
            f"Template indent filter output exceeds the {_MAX_REPEAT}-char cap"
        )
    return _jinja_do_indent(s, width=width, first=first, blank=blank)


def _filter_format(value, *args, **kwargs) -> str:
    """Bounded replacement for Jinja2's ``format`` filter."""
    fmt = str(value)
    _guard_printf(fmt, kwargs or args)
    result = _jinja_do_format(fmt, *args, **kwargs)
    if len(result) > _MAX_REPEAT:
        raise SecurityError(
            f"Template format filter output exceeded the {_MAX_REPEAT}-char cap"
        )
    return result


@pass_environment
def _filter_wordwrap(
    environment,
    s,
    width=79,
    break_long_words=True,
    wrapstring=None,
    break_on_hyphens=True,
) -> str:
    """Bounded replacement for Jinja2's ``wordwrap`` filter."""
    ws = environment.newline_sequence if wrapstring is None else str(wrapstring)
    if len(ws) > _MAX_REPEAT:
        raise SecurityError(
            f"Template wordwrap filter wrapstring exceeds the {_MAX_REPEAT}-char cap"
        )
    s_str = str(s)
    if isinstance(width, int) and width > 0:
        max_lines = max(len(s_str) // width, s_str.count("\n")) + 1
        if len(s_str) + max_lines * len(ws) > _MAX_REPEAT:
            raise SecurityError(
                f"Template wordwrap filter output exceeds the {_MAX_REPEAT}-char cap"
            )
    return _jinja_do_wordwrap(
        environment,
        s_str,
        width=width,
        break_long_words=break_long_words,
        wrapstring=wrapstring,
        break_on_hyphens=break_on_hyphens,
    )


def _filter_batch(value, linecount, fill_with=None):
    """Bounded replacement for Jinja2's ``batch`` filter."""
    if isinstance(linecount, int) and linecount > _MAX_REPEAT:
        raise SecurityError(
            f"Template batch filter size {linecount} exceeds the {_MAX_REPEAT}-item cap"
        )
    return _jinja_do_batch(value, linecount, fill_with=fill_with)


def _filter_slice(value, slices, fill_with=None):
    """Bounded replacement for Jinja2's ``slice`` filter."""
    if isinstance(slices, int) and slices > _MAX_REPEAT:
        raise SecurityError(
            f"Template slice filter count {slices} exceeds the {_MAX_REPEAT}-item cap"
        )
    return _jinja_do_slice(value, slices, fill_with=fill_with)


@pass_eval_context
def _filter_tojson(eval_ctx, value, indent=None):
    """Bounded replacement for Jinja2's ``tojson`` filter."""
    if (isinstance(indent, int) and indent > _MAX_JSON_INDENT) or (
        isinstance(indent, str) and len(indent) > _MAX_JSON_INDENT
    ):
        raise SecurityError(
            f"Template tojson indent exceeds the {_MAX_JSON_INDENT}-char cap"
        )
    result = _jinja_do_tojson(eval_ctx, value, indent=indent)
    if len(result) > _MAX_OUTPUT:
        raise SecurityError(
            f"Template tojson output exceeded the {_MAX_OUTPUT}-char cap"
        )
    return result


# Post content is plain text (Mastodon/Bluesky statuses, email bodies),
# never HTML — no autoescaping.
env = CappedSandbox(autoescape=False)
env.globals.pop("lipsum", None)
env.globals["range"] = _capped_range
env.filters["date_short"] = _filter_date_short
env.filters["date_iso"] = _filter_date_iso
env.filters["join"] = _filter_join
env.filters["replace"] = _filter_replace
env.filters["center"] = _filter_center
env.filters["indent"] = _filter_indent
env.filters["format"] = _filter_format
env.filters["wordwrap"] = _filter_wordwrap
env.filters["batch"] = _filter_batch
env.filters["slice"] = _filter_slice
env.filters["tojson"] = _filter_tojson

# Jinja2 identifiers cannot contain colons, but the original engine exposed
# {{ date:iso }} and {{ date:short }}. Normalize those two tokens before
# compilation so every existing stored template keeps rendering.
_LEGACY_DATE_TOKENS = {
    "date:iso": "date_iso",
    "date:short": "date_short",
}

# Only rewrite inside {{ ... }} expressions. A blanket str.replace would
# also mangle string literals and plain template prose that mentions the
# token text (e.g. "format: date:iso").
_EXPRESSION_RE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)


def _format_hashtags(tags) -> str:
    """Format a list of tags as hashtag string.

    Tags that differ only by punctuation or case are equivalent after
    cleaning (#opensource for both "open source" and "Open-Source"), so
    dedupe case-insensitively on the cleaned form, preserving first-seen
    order.

    Unicode-aware: accented and other non-ASCII letters are kept
    (#Attualità stays #Attualità, issue #44). The tag is NFC-normalized
    first so a decomposed é (e + combining accent) stays one letter
    instead of collapsing to #e.
    """
    if not tags:
        return ""
    hashtags = []
    seen = set()
    for tag in tags:
        # isalnum covers L*/N* (letters + numbers in every script); Mn/Mc
        # combining marks are kept when attached to a kept base so Indic
        # matras, viramas and Thai tone marks survive (NFC cannot compose
        # those into single codepoints).
        clean_chars: list[str] = []
        for ch in unicodedata.normalize("NFC", str(tag)):
            if ch.isalnum():
                clean_chars.append(ch)
            elif unicodedata.category(ch) in ("Mn", "Mc") and clean_chars:
                clean_chars.append(ch)
        clean = "".join(clean_chars)
        if not clean:
            continue
        # lower(), not casefold(): casefold decomposes some codepoints
        # (e.g. U+01F0) back into base + combining mark, defeating NFC.
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        hashtags.append(f"#{clean}")
    return " ".join(hashtags)


# ── URL hygiene + hashtag filters ────────────────────────────────────────────

_DEFAULT_TRACKING = ("utm_source", "utm_medium", "utm_campaign", "utm_term",
                     "utm_content", "fbclid", "gclid", "msclkid", "dclid",
                     "mc_cid", "mc_eid", "igshid", "twclid", "vero_id", "spm")


def _extra_tracking_keys(extra) -> set[str]:
    """Normalize a `clean_url` extra argument (str, list, tuple, set) to keys."""
    if extra is None:
        return set()
    if isinstance(extra, str):
        if "," in extra or ";" in extra:
            parts = extra.split(",")
            parts = [p for piece in parts for p in piece.split(";")]
        else:
            parts = extra.split()
    elif isinstance(extra, (list, tuple, set, frozenset)):
        parts = list(extra)
    else:
        return set()
    return {str(p).strip().lower() for p in parts if str(p).strip()}


def _filter_clean_url(value, extra=None) -> str:
    """Jinja filter: strip tracking params from a URL, preserving the rest.

    Any query parameter whose key starts with ``utm_`` (case-insensitive,
    percent-decoded) plus the keys in ``_DEFAULT_TRACKING`` is dropped;
    ``extra`` (a comma-separated string or a list of key names, lowered)
    adds more. Everything else survives byte-for-byte: parameter order,
    percent-encoding, ``;``-separated oddities, and the fragment. If
    nothing was stripped the input is returned byte-identical. Non-URLs,
    empty values, and unparsable strings come back unchanged — filters
    must never raise, templates post to real social accounts.
    """
    if not isinstance(value, str) or not value:
        return value
    strip = set(_DEFAULT_TRACKING) | _extra_tracking_keys(extra)
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if not parts.query:
        return value
    kept = []
    dropped = False
    for piece in parts.query.split("&"):
        keypart = piece.split("=", 1)[0]
        norm = unquote(keypart).lower()
        if norm in strip or norm.startswith("utm_"):
            dropped = True
            continue
        kept.append(piece)
    if not dropped:
        return value
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, "&".join(kept), parts.fragment)
    )


def _filter_utm(value, source=None, medium=None, campaign=None, term=None,
                content=None) -> str:
    """Jinja filter: append UTM parameters to a URL, merging with existing ones.

    ``{{ link | utm('mastodon') }}`` or named
    ``{{ link | utm(source=..., medium=..., campaign=..., term=..., content=...) }}``.
    Only the five ``utm_*`` keys are produced; None/empty values are
    skipped. Specified keys override same-named entries already in the
    query; all other existing params keep their original order first,
    then the utm additions. With no usable arguments the input is
    returned byte-identical; garbage input comes back unchanged.
    """
    if not isinstance(value, str) or not value:
        return value
    additions = [
        ("utm_" + key, val) for key, val in
        (("source", source), ("medium", medium), ("campaign", campaign),
         ("term", term), ("content", content))
        if val is not None and str(val) != ""
    ]
    if not additions:
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if not parts.netloc:
        # Not an absolute URL (garbage or a relative path): leave it alone.
        return value
    overridden = {key for key, _ in additions}
    # Case-insensitive override matching: a URL carrying ?UTM_SOURCE=... must
    # not end up with both spellings after the merge.
    overridden_lower = {key.lower() for key in overridden}
    params = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in overridden_lower
    ]
    params.extend(additions)
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path,
         urlencode(params, doseq=True, quote_via=quote), parts.fragment)
    )


def _tag_normalize(value) -> list[str] | None:
    """Normalize a hashtags-filter value to a plain list of tag strings.

    Accepts a list/tuple of tags or a comma/space/semicolon-separated
    string. Returns None for anything else (unknown shape).
    """
    if isinstance(value, (list, tuple)):
        return [str(t) for t in value if str(t).strip()]
    if isinstance(value, str):
        if "," in value or ";" in value:
            pieces = [p for chunk in value.split(",") for p in chunk.split(";")]
        else:
            pieces = value.split()
        return [p.strip() for p in pieces if p.strip()]
    return None


def _filter_hashtags(value, exclude=None) -> str:
    """Jinja filter: convert a tag list to #hashtags, dropping excluded tags.

    ``{{ item['tags'] | hashtags(exclude='internal,heartbeat') }}``. The
    value and the exclude list may each be a list/tuple or a
    comma/space/semicolon-separated string; matching is NFKC + casefold
    after trimming. Cleaning, dedupe and unicode handling are delegated
    to the existing ``_format_hashtags`` helper. Unknown or empty input
    yields "" (never an exception). Note: the context variable
    ``{{ hashtags }}`` and this filter live in separate Jinja namespaces
    and are independent.
    """
    tags = _tag_normalize(value)
    if not tags:
        return ""
    if exclude is not None:
        excl = {
            unicodedata.normalize("NFKC", t).casefold().strip().lstrip("#")
            for t in (_tag_normalize(exclude) or [])
            if t.strip()
        }
        tags = [
            t for t in tags
            if unicodedata.normalize("NFKC", t).casefold().strip().lstrip("#")
            not in excl
        ]
    return _format_hashtags(tags)


_HASHTAG_TOKEN_RE = re.compile(r"(?:^|(?<=\s))#(\w+)")


def _filter_strip_hashtags(value) -> str:
    """Jinja filter: remove inline ``#hashtags`` from plain text.

    Useful for Mastodon RSS feeds where hashtags appear both in the tag list
    and inside the post body. URL fragments (``https://example.com/a#section``)
    and purely numeric references (``#123``) are left intact. Non-string or
    empty input passes through unchanged.
    """
    if not isinstance(value, str) or not value:
        return value
    removed = False

    def _replace(match: re.Match) -> str:
        nonlocal removed
        if not any(ch.isalpha() for ch in match.group(1)):
            return match.group(0)
        removed = True
        return ""

    stripped = _HASHTAG_TOKEN_RE.sub(_replace, value)
    if not removed:
        return value
    lines = []
    for line in stripped.splitlines():
        cleaned = re.sub(r"[ \t]{2,}", " ", line)
        cleaned = re.sub(r"[ \t]+([,.!?;:])", r"\1", cleaned).strip()
        lines.append(cleaned)
    result = "\n".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


env.filters["clean_url"] = _filter_clean_url
env.filters["utm"] = _filter_utm
env.filters["hashtags"] = _filter_hashtags
env.filters["strip_hashtags"] = _filter_strip_hashtags
env.filters["slug"] = _filter_slug


def _normalize(template: str) -> str:
    """Rewrite legacy colon date tokens into Jinja2-safe identifiers.

    Only inside ``{{ ... }}`` expressions, leaving string literals and
    plain template text untouched.
    """

    def _fix_expression(match: re.Match) -> str:
        inner = match.group(1)
        # Quoted literals are left alone: rewriting inside them changed
        # {{ item["date:short"] }} into a lookup of a different key, and
        # {{ "date:iso" }} into a variable reference.
        if '"' in inner or "'" in inner:
            return match.group(0)
        for old, new in _LEGACY_DATE_TOKENS.items():
            inner = inner.replace(old, new)
        return "{{" + inner + "}}"

    return _EXPRESSION_RE.sub(_fix_expression, template)


def _build_context(item: dict, feed_name: str = "", rich: bool = False) -> dict:
    """Build the Jinja2 context from a feed item dict.

    With ``rich=True`` (facet-aware destinations), ``content_html`` is
    converted to plain text where each http(s) anchor becomes its visible
    text wrapped in private-use marker pairs, and every other string field —
    including the embedded ``item`` dict — is scrubbed of that marker range,
    so only the converter can emit markers and feed content cannot forge a
    link facet.
    """
    date_str = item.get("date", "")
    context = {
        "title": item.get("title", ""),
        "link": item.get("link", ""),
        "summary": item.get("summary", ""),
        "content": item.get("content", ""),
        "content_link": item.get("content_link", ""),
        "content_html": item.get("content_html") or "",
        "author": item.get("author", ""),
        "date": date_str,
        "date_iso": _format_date(date_str, "%Y-%m-%dT%H:%M:%S"),
        "date_short": _format_date(date_str, "%Y-%m-%d"),
        "tags": item.get("tags", []) or [],
        "hashtags": _format_hashtags(item.get("tags", [])),
        "categories": item.get("categories", {}) or {},
        "image_url": item.get("image_url", ""),
        "image_alt": item.get("image_alt") or "",
        "feed_name": feed_name or "",
        # Full item dict for power users: {{ item.title }}, {{ item['link'] }}
        "item": item,
    }
    if rich:
        converted = _html_to_rich(item.get("content_html") or "")
        context["content_html"] = converted
        context["item"] = {
            key: _scrub_pua(value) for key, value in item.items()
        }
        context["item"]["content_html"] = converted
        for key, value in context.items():
            if key in ("content_html", "item"):
                continue
            context[key] = _scrub_pua(value)
    return context


def _render_streaming(template: str, context: dict) -> str:
    """Compile and stream a template via ``generate()``, enforcing per-render
    budgets and aborting immediately if cumulative output exceeds ``_MAX_OUTPUT``.
    """
    compiled = env.from_string(_normalize(template or ""))
    range_token = _render_range_budget.set([0])
    loop_token = _render_loop_budget.set([0])
    try:
        chunks: list[str] = []
        total = 0
        for chunk in compiled.generate(**context):
            total += len(chunk)
            if total > _MAX_OUTPUT:
                raise SecurityError(
                    f"Template output exceeded the {_MAX_OUTPUT}-char cap"
                )
            chunks.append(chunk)
        return "".join(chunks)
    finally:
        _render_loop_budget.reset(loop_token)
        _render_range_budget.reset(range_token)


def render_template(template: str, item: dict, feed_name: str = "") -> str:
    """Render a template string with feed item data.

    Args:
        template: Jinja2 template string with {{ variable }} placeholders
        item: Feed item dict from feed_parser
        feed_name: Optional name of the owning feed ({{ feed_name }})

    Returns:
        Rendered string ready for posting.

    Raises:
        jinja2.TemplateSyntaxError on malformed templates.
        jinja2.exceptions.SecurityError on sandbox violations or oversized output.
    """
    context = _build_context(item, feed_name)
    return _render_streaming(template, context)


# ── Rich rendering (facet-aware plain-text destinations) ─────────────────────
#
# Private-use-area markers wrap anchors recovered from content_html during
# rich rendering. Only _html_to_rich may emit them: render_template_rich
# scrubs the whole marker range from every other context field, so hostile
# feed content cannot forge a marker pair (which would linkify arbitrary
# text to an arbitrary URL — a phishing upgrade over the bare-URL facets
# build_facets already creates).
_RICH_START = "\ue000"
_RICH_SEP = "\ue001"
_RICH_END = "\ue002"
_PUA_RE = re.compile("[\ue000-\ue00f]")
_RICH_LINK_RE = re.compile(
    re.escape(_RICH_START) + r"(.*?)" + re.escape(_RICH_SEP)
    + r"(.*?)" + re.escape(_RICH_END),
    re.DOTALL,
)


def _scrub_pua(value):
    """Recursively strip the marker range from strings in nested structures.

    Lists (item["tags"], item["image_urls"]), dicts, and nested combinations
    all get scrubbed, so a hostile feed cannot smuggle marker codepoints into
    the rendered output through {{ tags | join(' ') }}, {{ item.tags[0] }}, etc.
    """
    if isinstance(value, str):
        return _PUA_RE.sub("", value)
    if isinstance(value, list):
        return [_scrub_pua(entry) for entry in value]
    if isinstance(value, dict):
        return {key: _scrub_pua(entry) for key, entry in value.items()}
    return value


class _RichHTMLParser(HTMLParser):
    """Convert sanitized HTML to text, wrapping http(s) anchors in markers.

    Mirrors feed_parser.html_to_text's output shape (block closes and <br>
    become newlines, <li> a bullet, whitespace normalized) so a rich render
    reads like the plain-text conversion users already expect. Anchors whose
    href is http(s) render as ``<MARK>text<SEP>url<END>``; other anchors
    (mailto, relative — the sanitizer already strips foreign schemes) keep
    their text only.
    """

    _BLOCK = {
        "p", "div", "section", "article", "blockquote", "pre",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol",
        "table", "tr", "figure", "figcaption",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._href: str | None = None
        self._anchor: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "hr"):
            # Inside an anchor the newline belongs to the anchor text, not
            # the surrounding document — otherwise the marker pair would
            # only wrap the text after the break.
            if self._href is not None:
                self._anchor.append("\n")
            else:
                self.out.append("\n")
        elif tag == "li":
            if self._href is not None:
                self._anchor.append("\n• ")
            else:
                self.out.append("\n• ")
        elif tag == "a":
            self._href = dict(attrs).get("href")
            self._anchor = []

    def handle_endtag(self, tag):
        if tag == "a":
            text = re.sub(r"\s+", " ", "".join(self._anchor)).strip()
            href = (self._href or "").strip()
            if text and href and href.startswith(("http://", "https://")):
                text = _PUA_RE.sub("", text)
                href = _PUA_RE.sub("", href)
                if text and href:
                    self.out.append(_RICH_START + text + _RICH_SEP + href + _RICH_END)
            elif text:
                self.out.append(_PUA_RE.sub("", text))
            self._href = None
            self._anchor = []
        elif tag in self._BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._href is not None:
            self._anchor.append(data)
        else:
            self.out.append(_PUA_RE.sub("", data))

    def close(self):
        super().close()
        # An anchor left open at EOF (defensive: nh3 balances tags at ingest)
        # still flushes its collected text instead of dropping it.
        if self._href is not None or self._anchor:
            text = re.sub(r"\s+", " ", "".join(self._anchor)).strip()
            if text:
                self.out.append(_PUA_RE.sub("", text))
            self._href = None
            self._anchor = []


def _html_to_rich(html_str: str) -> str:
    """Sanitized article HTML -> plain text with marker-wrapped anchors."""
    if not isinstance(html_str, str) or not html_str:
        return ""
    parser = _RichHTMLParser()
    parser.feed(html_str)
    parser.close()
    text = "".join(parser.out)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.split("\n")]
    out: list[str] = []
    blank = True
    for ln in lines:
        if not ln:
            if blank:
                continue
            out.append("")
            blank = True
            continue
        out.append(ln)
        blank = False
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def _extract_rich_links(rendered: str) -> tuple[str, list[tuple[int, int, str]]]:
    """Strip marker pairs from a rendered string, recovering link spans.

    Returns (text, links) where links are (char_start, char_end, uri)
    pointing at the anchor text's position in the returned text.
    """
    parts: list[str] = []
    links: list[tuple[int, int, str]] = []
    length = 0
    last = 0
    for match in _RICH_LINK_RE.finditer(rendered):
        chunk = rendered[last:match.start()]
        parts.append(chunk)
        length += len(chunk)
        anchor_text, uri = match.group(1), match.group(2)
        links.append((length, length + len(anchor_text), uri))
        parts.append(anchor_text)
        length += len(anchor_text)
        last = match.end()
    parts.append(rendered[last:])
    text = "".join(parts)
    if _PUA_RE.search(text):
        # A template filter sliced through a marker pair (e.g.
        # {{ content_html | truncate(50) }}), leaving dangling markers. The
        # surviving spans' positions are no longer trustworthy and the
        # markers must never leak into visible post text: scrub everything
        # and fall back to bare-URL facet detection only. A cut between the
        # separator and the end marker also leaves the URL tail attached to
        # visible text — strip that residue before the marker characters.
        text = re.sub(_RICH_SEP + r"[^\ue000-\ue00f]*", "", text)
        text = _PUA_RE.sub("", text)
        return text, []
    return text, links


def render_template_rich(
    template: str, item: dict, feed_name: str = ""
) -> tuple[str, list[tuple[int, int, str]]]:
    """Render for a facet-aware plain-text destination (Bluesky).

    Like render_template, but ``content_html`` converts to plain text where
    each http(s) anchor becomes its visible text, recovered as a link span
    into the returned text. Other variables render identically to
    render_template. Returns (text, links) with links as
    (char_start, char_end, uri).

    Raises the same exceptions as render_template.
    """
    context = _build_context(item, feed_name, rich=True)
    result = _render_streaming(template, context)
    return _extract_rich_links(result)


def validate_template(template: str) -> None:
    """Raise TemplateSyntaxError or SecurityError if the template is invalid.

    Used by the echo create/edit/import handlers to reject malformed or
    disallowed templates at save/import time instead of marking posts
    gave_up later.
    """
    env.parse(_normalize(template or ""))


def available_variables() -> list[dict]:
    """Return description of available template variables for UI display."""
    return [
        {"var": "{{ title }}", "desc": "Post title"},
        {"var": "{{ link }}", "desc": "Post URL"},
        {"var": "{{ content_link }}", "desc": "First link inside the post content (link-blogs)"},
        {"var": "{{ summary }}", "desc": "Post summary/excerpt"},
        {"var": "{{ content }}", "desc": "Full post content (HTML cleaned)"},
        {"var": "{{ content_html }}", "desc": "Full content as sanitized HTML (links/formatting kept; renders in webhook bodies; on Bluesky becomes clean text with clickable article links)"},
        {"var": "{{ author }}", "desc": "Author name"},
        {"var": "{{ date }}", "desc": "Publication date (raw)"},
        {"var": "{{ date_iso }}", "desc": "ISO 8601 date (2024-01-15T09:30:00)"},
        {"var": "{{ date_short }}", "desc": "Short date (2024-01-15)"},
        {"var": "{{ any | date_short }}", "desc": "Filter: format ISO/RFC822 date as YYYY-MM-DD"},
        {"var": "{{ any | date_iso }}", "desc": "Filter: format ISO/RFC822 date as YYYY-MM-DDTHH:MM:SS"},
        {"var": "{{ any | slug }}", "desc": "Filter: make a string safe for filenames/URL paths — lowercase, spaces and underscores become dashes, punctuation dropped (use in GitHub path templates, e.g. {{ title | slug }})"},
        {"var": "{{ tags }}", "desc": "Raw tag list"},
        {"var": "{{ hashtags }}", "desc": "Feed tags as #hashtags"},
        {"var": "{{ categories }}", "desc": "RSS/Atom categories keyed by domain (and #fragment); e.g. {{ categories['item-category-type'] }}"},
        {"var": "{{ image_url }}", "desc": "First image URL from the item"},
        {"var": "{{ image_alt }}", "desc": "First image's alt text from the feed (may be empty). Not needed for attached images — alt text is sent automatically where supported"},
        {"var": "{{ feed_name }}", "desc": "Name of the source feed"},
        {"var": "{{ item.title }}", "desc": "Any item field via the item dict"},
        {"var": "{{ link | clean_url }}", "desc": "Strip UTM/tracking params from a URL (utm_*, fbclid, gclid, ...); everything else is preserved"},
        {"var": "{{ link | utm('mastodon') }}", "desc": "Append tracking params to a URL: utm(source, medium=, campaign=, term=, content=)"},
        {"var": "{{ item['tags'] | hashtags(exclude='internal,heartbeat') }}", "desc": "Convert a tag list to #hashtags, dropping the listed ones (comma/whitespace separated)"},
        {"var": "{{ content | strip_hashtags }}", "desc": "Remove inline #hashtags from text (useful for Mastodon RSS feeds). Leaves URL fragments and numeric refs like #123 intact"},
    ]
