"""Tests for the Jinja2 post template engine (conditionals, filters, sandbox)."""

import pytest
from jinja2 import TemplateSyntaxError
from jinja2.exceptions import SecurityError

from template_engine import render_template, render_template_rich, validate_template


ITEM = {
    "id": "abc123",
    "title": "A Post Title",
    "link": "https://example.com/post",
    "summary": "A short summary sentence that goes on for a while so truncation is testable.",
    "content": "Full content",
    "author": "Jane Doe",
    "date": "2024-01-15T09:30:00Z",
    "tags": ["python", "web"],
    "image_url": "https://example.com/img.jpg",
}


class TestJinja2Features:
    def test_conditional_when_summary_present(self):
        template = (
            "{% if summary %}{{ title }} - {{ summary | truncate(20) }}"
            "{% else %}{{ title }} {{ link }}{% endif %}"
        )
        result = render_template(template, ITEM)
        assert result.startswith("A Post Title - A short summary")
        assert "https://example.com/post" not in result

    def test_conditional_else_branch(self):
        template = "{% if author == 'Nobody' %}A{% else %}{{ title }}{% endif %}"
        assert render_template(template, ITEM) == "A Post Title"

    def test_truncate_filter(self):
        result = render_template("{{ title | truncate(5) }}", ITEM)
        assert result == "A..."

    def test_default_filter_on_missing(self):
        result = render_template("{{ missing_var | default('fallback') }}", ITEM)
        assert result == "fallback"

    def test_default_filter_on_empty_with_boolean(self):
        # Jinja2's default() only replaces undefined unless boolean=true.
        item = dict(ITEM, author="")
        result = render_template("{{ author | default('Anonymous', true) }}", item)
        assert result == "Anonymous"

    def test_item_dict_dot_access(self):
        assert render_template("{{ item.title }}", ITEM) == "A Post Title"

    def test_item_dict_subscript_access(self):
        assert render_template("{{ item['link'] }}", ITEM) == "https://example.com/post"

    def test_item_raw_list_index(self):
        result = render_template("{{ item['tags'][0] }}", ITEM)
        assert result == "python"

    def test_feed_name_variable(self):
        result = render_template("{{ feed_name }}: {{ title }}", ITEM, feed_name="My Feed")
        assert result == "My Feed: A Post Title"

    def test_feed_name_empty_by_default(self):
        assert render_template("{{ feed_name }}", ITEM) == ""

    def test_date_iso_variable(self):
        assert render_template("{{ date_iso }}", ITEM) == "2024-01-15T09:30:00"

    def test_date_short_variable(self):
        assert render_template("{{ date_short }}", ITEM) == "2024-01-15"

    def test_tags_variable(self):
        assert render_template("{{ tags }}", ITEM) == "['python', 'web']"

    def test_legacy_colon_syntax_in_conditional(self):
        template = "{% if date_short %}{{ date:short }}{% endif %}"
        assert render_template(template, ITEM) == "2024-01-15"

    def test_loop_over_tags(self):
        template = "{% for tag in tags %}#{{ tag }} {% endfor %}"
        assert render_template(template, ITEM) == "#python #web "


class TestCategories:
    def test_categories_by_fragment_key(self):
        item = dict(
            ITEM,
            categories={
                "item-category-type": "MUNICIPIO 7 - PONENTE",
                "http://albopop.it/specs#item-category-type": "MUNICIPIO 7 - PONENTE",
                "item-category-uid": "DGM7 32/2026",
            },
        )
        template = (
            "[{{ categories['item-category-type'] }}] {{ title }} "
            "{{ categories['item-category-uid'] }}"
        )
        assert render_template(template, item) == (
            "[MUNICIPIO 7 - PONENTE] A Post Title DGM7 32/2026"
        )

    def test_categories_missing_defaults_empty(self):
        item = dict(ITEM, categories={})
        assert render_template("{{ categories['item-category-type'] | default('') }}", item) == ""

    def test_categories_empty_when_absent(self):
        # Items without the key (legacy / drip-redelivered) still render.
        assert render_template("{{ categories }}", ITEM) == "{}"

class TestLegacyCompatibility:
    """The old regex engine's documented syntax must keep rendering."""

    def test_legacy_date_iso_token(self):
        assert render_template("{{ date:iso }}", ITEM) == "2024-01-15T09:30:00"

    def test_legacy_date_short_token(self):
        assert render_template("{{ date:short }}", ITEM) == "2024-01-15"

    def test_legacy_combined(self):
        template = "{{ title }} {{ link }} ({{ date:short }})"
        assert render_template(template, ITEM) == (
            "A Post Title https://example.com/post (2024-01-15)"
        )

    def test_unknown_variable_renders_empty(self):
        assert render_template("{{ nope }}", ITEM) == ""

    def test_whitespace_insensitive(self):
        assert render_template("{{   title   }}", ITEM) == "A Post Title"

    def test_literal_prose_with_token_text_preserved(self):
        # "date:iso" outside {{ }} is plain text and must not be rewritten.
        template = "Format date:iso is the spec. {{ title }} {{ date:iso }}"
        assert render_template(template, ITEM) == (
            "Format date:iso is the spec. A Post Title 2024-01-15T09:30:00"
        )

    def test_normalize_handles_multiple_expressions(self):
        template = "{{ title }} | {{ date:short }} | {{ date:iso }}"
        assert render_template(template, ITEM) == (
            "A Post Title | 2024-01-15 | 2024-01-15T09:30:00"
        )

    def test_first_filter_on_empty_tags(self):
        item = dict(ITEM, tags=[])
        assert render_template("{{ item['tags'] | first }}", item) == ""

    def test_first_filter_on_present_tags(self):
        assert render_template("{{ item['tags'] | first }}", ITEM) == "python"


class TestValidation:
    def test_valid_template_passes(self):
        validate_template("{{ title }} {{ link }}")

    def test_unclosed_tag_raises(self):
        with pytest.raises(TemplateSyntaxError):
            validate_template("{% if summary %}oops")

    def test_unclosed_variable_raises(self):
        with pytest.raises(TemplateSyntaxError):
            validate_template("{{ title")

    def test_render_malformed_raises(self):
        with pytest.raises(TemplateSyntaxError):
            render_template("{% if summary %}", ITEM)


class TestSandbox:
    def test_dunder_access_renders_empty(self):
        # Jinja2 3.1.6 turns unsafe attribute access into an undefined that
        # renders empty; the protection is that chaining off it raises.
        assert render_template("{{ ''.__class__ }}", ITEM) == ""

    def test_mro_chain_blocked(self):
        with pytest.raises(SecurityError):
            render_template("{{ item.__class__.__mro__ }}", ITEM)

    def test_rce_chain_blocked(self):
        with pytest.raises(SecurityError):
            render_template("{{ [].__class__.__base__.__subclasses__() }}", ITEM)

    def test_mro_index_chain_blocked(self):
        with pytest.raises(SecurityError):
            render_template("{{ item.__class__.__mro__[1].__subclasses__() }}", ITEM)

    def test_plain_braces_not_an_expression(self):
        assert render_template("Plain { text } here", ITEM) == "Plain { text } here"

    def test_repeat_oversized_refused(self):
        # `{{ 'A' * 50000000 }}` rendered a 50 MB string in ~0.2s before the
        # cap; the `*` operator must be bounded before it allocates.
        with pytest.raises(SecurityError):
            render_template("{{ 'A' * 50000000 }}", ITEM)

    def test_nested_repeat_refused(self):
        # `{% set a = 'A' * 100000 %}{{ a * 100000 }}` requested ~10 GB.
        with pytest.raises(SecurityError):
            render_template("{% set a = 'A' * 100000 %}{{ a * 100000 }}", ITEM)

    def test_small_repeat_allowed(self):
        # The cap must not break legitimate repetition.
        assert render_template("{{ '-' * 5 }}", ITEM) == "-----"

    def test_output_backstop_refused(self):
        # 100000 iterations * 11 chars = 1.1M > the 1M output backstop,
        # exercised independent of the `*` operator.
        with pytest.raises(SecurityError):
            render_template(
                "{% for i in range(100000) %}xxxxxxxxxxx{% endfor %}", ITEM
            )

    def test_output_backstop_refused_within_range_cap(self):
        # 25 iterations * 50,000 chars = 1.25M > 1M output backstop, staying
        # under both _MAX_RANGE (100) and _MAX_REPEAT (100,000).
        with pytest.raises(SecurityError):
            render_template(
                "{% for i in range(25) %}{{ 'x' * 50000 }}{% endfor %}", ITEM
            )

    def test_exponentiation_refused(self):
        with pytest.raises(SecurityError):
            render_template("{{ (2 ** 100000) > 0 }}", ITEM)
        with pytest.raises(SecurityError):
            validate_template("{{ (2 ** 100000) > 0 }}")

    def test_repeated_integer_squaring_refused(self):
        # Repeated squaring via {% set %} grows bit length exponentially:
        # 2 -> 4 -> 16 -> 256 -> ... exceeds 1,024 bits well before 12 steps.
        squaring = (
            "{% set x = 2 %}"
            + "{% set x = x * x %}" * 12
            + "{{ x > 0 }}"
        )
        with pytest.raises(SecurityError):
            render_template(squaring, ITEM)

    def test_small_integer_multiplication_allowed(self):
        assert render_template("{{ 6 * 7 }}", ITEM) == "42"

    def test_nested_range_loops_refused(self):
        # Single range() call over cap
        with pytest.raises(SecurityError):
            render_template(
                "{% for i in range(500) %}{% for j in range(500) %}{% endfor %}{% endfor %}NESTED_OK",
                ITEM,
            )
        # Per-call sizes within cap (50 <= 100) but cumulative iterations
        # exceed the per-render budget (50 * 50 = 2500 > 500).
        with pytest.raises(SecurityError):
            render_template(
                "{% for i in range(50) %}{% for j in range(50) %}{% endfor %}{% endfor %}NESTED_OK",
                ITEM,
            )

    def test_range_budget_isolated_per_render(self):
        # Separate renders each get a fresh range() budget.
        tpl = "{% for i in range(100) %}{% endfor %}ok"
        for _ in range(10):
            assert render_template(tpl, ITEM) == "ok"

    def test_deep_loop_nesting_refused(self):
        tpl = (
            "{% for a in tags %}{% for b in tags %}{% for c in tags %}"
            "{{ a }}{{ b }}{{ c }}"
            "{% endfor %}{% endfor %}{% endfor %}"
        )
        with pytest.raises(SecurityError):
            validate_template(tpl)
        with pytest.raises(SecurityError):
            render_template(tpl, ITEM)

    def test_lipsum_global_removed(self):
        from template_engine import env

        assert "lipsum" not in env.globals

    def test_macro_callblock_and_recursive_for_rejected_at_parse(self):
        macro_tpl = (
            '{% macro r(n) %}{% if n > 0 %}{{ r(n - 1) }}{% else %}ok{% endif %}'
            '{% endmacro %}{"macro": "{{ r(10) }}"}'
        )
        call_tpl = "{% call foo() %}bar{% endcall %}"
        rec_for_tpl = (
            '{% set t = [1, [2, [3, [4]]]] %}{% for x in t recursive %}'
            '{% if x is iterable %}{{ loop(x) }}{% endif %}{% endfor %}{"rec": true}'
        )
        for tpl in (macro_tpl, call_tpl, rec_for_tpl):
            with pytest.raises(SecurityError):
                validate_template(tpl)
            with pytest.raises(SecurityError):
                render_template(tpl, ITEM)
            with pytest.raises(SecurityError):
                render_template_rich(tpl, ITEM)

    @pytest.mark.parametrize(
        "name,tpl",
        [
            (
                "concat_tilde",
                '{% set ns = namespace(s="m" * 50000) %}'
                "{% for _ in range(5) %}{% set ns.s = ns.s ~ ns.s %}{% endfor %}"
                '{"len": {{ ns.s | length }}}',
            ),
            (
                "concat_plus",
                '{% set ns = namespace(s="m" * 50000) %}'
                "{% for _ in range(5) %}{% set ns.s = ns.s + ns.s %}{% endfor %}"
                '{"len": {{ ns.s | length }}}',
            ),
            (
                "nested_list_repeat",
                "{% set ns = namespace(c=0) %}"
                "{% for a in [0] * 30 %}{% for b in [0] * 30 %}"
                "{% set ns.c = ns.c + 1 %}"
                "{% endfor %}{% endfor %}"
                '{"iters": {{ ns.c }}}',
            ),
            (
                "recursive_macro",
                "{% macro r(n) %}{% if n > 0 %}{{ r(n - 1) }}{% else %}ok{% endif %}"
                '{% endmacro %}{"macro": "{{ r(10) }}"}',
            ),
            (
                "recursive_for",
                "{% set t = [1, [2, [3, [4]]]] %}"
                "{% for x in t recursive %}{% if x is iterable %}{{ loop(x) }}{% endif %}"
                '{% endfor %}{"rec": true}',
            ),
        ],
    )
    def test_five_dos_bypass_vectors_blocked(self, name, tpl):
        import webhook

        with pytest.raises(SecurityError):
            render_template(tpl, ITEM)
        with pytest.raises(SecurityError):
            render_template_rich(tpl, ITEM)
        with pytest.raises(ValueError, match="SecurityError"):
            webhook.normalize_body_template(tpl)

    def test_plus_sequence_concat_caps_and_allows_small(self):
        assert render_template("{{ title + ' - ' + author }}", ITEM) == "A Post Title - Jane Doe"
        assert render_template("{{ title ~ ' - ' ~ author }}", ITEM) == "A Post Title - Jane Doe"
        assert render_template("{{ ([1, 2] + [3, 4]) | length }}", ITEM) == "4"
        assert render_template("{{ ((1, 2) + (3, 4)) | length }}", ITEM) == "4"

        with pytest.raises(SecurityError):
            render_template("{{ ('a' * 60000) + ('b' * 60000) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ ('a' * 60000) ~ ('b' * 60000) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ ([0] * 60000) + ([0] * 60000) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ ((0,) * 60000) + ((0,) * 60000) }}", ITEM)

    def test_loop_iteration_budget_applies_to_all_iterables_and_preserves_loop_vars(self):
        # Normal loop with loop.index / loop.length / loop.last keeps working.
        tpl = (
            "{% for tag in tags %}{{ loop.index }}/{{ loop.length }}:{{ tag }}"
            "{% if not loop.last %},{% endif %}{% endfor %}"
        )
        assert render_template(tpl, ITEM) == "1/2:python,2/2:web"

        # Filtered for-loop (`if false`) still counts iterations against budget.
        with pytest.raises(SecurityError):
            render_template("{% for x in [0] * 600 if false %}{{ x }}{% endfor %}", ITEM)

        # Large context list exceeds per-render loop budget.
        big_item = dict(ITEM, tags=[f"t{i}" for i in range(600)])
        with pytest.raises(SecurityError):
            render_template("{% for t in tags %}{{ t }}{% endfor %}", big_item)

        # Separate renders each get a fresh loop budget.
        small_loop = "{% for x in [0] * 200 %}{% endfor %}ok"
        for _ in range(5):
            assert render_template(small_loop, ITEM) == "ok"

    def test_streaming_output_aborts_early_before_finishing_loop(self):
        consumed = 0

        def tracked_stream():
            nonlocal consumed
            for i in range(100):
                consumed += 1
                yield f"chunk{i}"

        item = dict(ITEM, stream=tracked_stream())
        with pytest.raises(SecurityError):
            render_template("{% for t in item.stream %}{{ 'x' * 50000 }}{% endfor %}", item)
        # 21 * 50,000 = 1,050,000 > _MAX_OUTPUT (1,000,000); must stop at 21, not 100.
        assert consumed == 21

        consumed = 0
        item_rich = dict(ITEM, stream=tracked_stream())
        with pytest.raises(SecurityError):
            render_template_rich(
                "{% for t in item.stream %}{{ 'x' * 50000 }}{% endfor %}", item_rich
            )
        assert consumed == 21

    def test_amplifying_builtin_filters_bounded(self):
        # Normal usages continue to work.
        assert render_template("{{ tags | join(', ') }}", ITEM) == "python, web"
        assert render_template("{{ title | replace('Post', 'Blog') }}", ITEM) == "A Blog Title"
        assert render_template("{{ 'hi' | center(6) }}", ITEM) == "  hi  "
        assert render_template("{{ 'a\\nb' | indent(2, true) }}", ITEM) == "  a\n  b"
        assert render_template("{{ '%s: %d' | format('n', 3) }}", ITEM) == "n: 3"
        assert render_template("{{ '%s: %d' % ('n', 3) }}", ITEM) == "n: 3"
        assert render_template("{{ 10 % 3 }}", ITEM) == "1"
        assert render_template("{{ title | tojson }}", ITEM) == '"A Post Title"'

        # Oversized filter amplifications raise SecurityError.
        with pytest.raises(SecurityError):
            render_template("{{ ([0] * 1000) | join('x' * 200) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ ('a' * 1000) | replace('a', 'b' * 200) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ ('a' * 1000) | replace('', 'b' * 200) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ 'a' | center(200000) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ ('a\\n' * 1000) | indent(200, true) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ '%200000s' | format('a') }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ '%*s' | format(200000, 'a') }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ '%200000s' % 'a' }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ ('%(x)s' * 10) % {'x': 'a' * 20000} }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ 'a' | wordwrap(1, wrapstring='x' * 100001) }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ [1] | batch(200000, fill_with=0) | list }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ [1] | slice(200000, fill_with=0) | list }}", ITEM)
        with pytest.raises(SecurityError):
            render_template("{{ {'a': 1} | tojson(indent=200000) }}", ITEM)


