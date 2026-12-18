import json

import pytest

from box_agent.tools.web_search_runtime import _extract_web_search_payload


@pytest.mark.parametrize("source_id", ["opaque-source-id", "ref_opaque-source-id"])
def test_search_refs_preserve_source_id_as_alias_for_display_sort_id(source_id):
    payload = _extract_web_search_payload("web_search", json.dumps({
        "Result": {"WebResults": [{
            "Id": source_id, "SortId": 8,
            "Title": "Source", "Url": "https://example.com/weather",
        }]},
    }))
    assert payload is not None
    ref = payload["refs"][0]
    assert ref["reference_tag"] == "ref_8"
    assert ref["reference_aliases"] == ["ref_opaque-source-id"]
    assert ref["url"] == "https://example.com/weather"


@pytest.mark.parametrize("source_id", [None, "", "invalid id", "x" * 257])
def test_invalid_source_ids_do_not_create_citation_aliases(source_id):
    payload = _extract_web_search_payload("web_search", json.dumps({
        "Result": {"WebResults": [{
            "Id": source_id, "SortId": 2, "Url": "https://example.com",
        }]},
    }))
    assert payload is not None
    assert "reference_aliases" not in payload["refs"][0]


def test_search_result_without_url_does_not_register_a_clickable_source():
    assert _extract_web_search_payload("web_search", json.dumps({
        "Result": {"WebResults": [{"Id": "opaque-id", "SortId": 2}]},
    })) is None


def test_desktop_url_aliases_respect_site_filter_and_deduplicate_before_binding():
    from box_agent.tools.web_search_runtime import _dedupe_web_search_content

    url = "https://example.org/report"
    content = json.dumps({"refs": [
        {"sourceUrl": "//example.org/report", "title": "First"},
        {"article_url": url, "title": "Duplicate"},
        {"articleUrl": "elsewhere.org/report", "title": "Off site"},
    ]})
    filtered, new, duplicates, _, _ = _dedupe_web_search_content(content, set(), {"query": "site:example.org"})
    assert (new, duplicates) == (1, 1)
    assert json.loads(filtered)["SiteFilterDroppedCount"] == 1
    assert _extract_web_search_payload("web_search", filtered)["refs"] == [{"title": "First", "url": url}]


def test_desktop_url_aliases_reject_unusable_links_and_keep_image_metadata():
    image = "https://cdn.example.org/p.jpg?sig=a%2Fb"
    content = json.dumps({"refs": [
        {"url": "https://user:pass@example.org/", "articleUrl": "example.org:70000"},
        {"Snippet": ["report.pdf"]},
        {"Url": "", "Thumbnail": "https://bad host/p.jpg",
         "image_details": [{"url": "//cdn.example.org/p.jpg?sig=a%2Fb", "width": 640}]},
    ]})
    assert _extract_web_search_payload("web_search", content)["refs"] == [
        {"url": image, "images": [image], "image_details": [{"url": image, "width": 640}]},
    ]


def test_citation_binding_preserves_model_summary_and_rejects_numeric_aliases():
    from box_agent.tools.web_search_runtime import _bind_web_search_citations

    content = json.dumps({"type": "web_search", "refs": [{
        "title": "Source", "url": "https://example.com/one", "reference_tag": "ref_1",
        "reference_aliases": ["ref_1", "ref_source"],
    }]})
    visible, model = _bind_web_search_citations(content, "Condensed summary")
    ref = json.loads(visible)["refs"][0]
    assert ref["reference_tag"].startswith("ref_web_")
    assert ref["reference_aliases"] == ["ref_source"]
    assert model.startswith("Condensed summary")
    assert ref["reference_tag"] in model
    assert ref["url"] in model


@pytest.mark.parametrize("content", ["not JSON", "[]", '{"refs": []}', '{"refs": [null, {"url": "invalid"}]}'])
def test_citation_binding_leaves_unusable_results_unchanged(content):
    from box_agent.tools.web_search_runtime import _bind_web_search_citations

    assert _bind_web_search_citations(content, content) == (content, content)
