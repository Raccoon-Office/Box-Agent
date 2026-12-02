import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"


@pytest.fixture
def revisions(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import publication_targets
    import review
    import verify

    deck = tmp_path / "deck"
    deck.mkdir()
    pptx = deck / "presentation.pptx"
    legacy = deck / "preview"

    def export(source, folder, source_sha256):
        assert review.file_hash(source) == source_sha256
        pdf = folder / "export.pdf"
        pdf.write_bytes(b"%PDF fixture for " + source.read_bytes())
        return pdf, "16.0"

    def raster(_renderer, _pdf, folder):
        path = folder / "slide-1.png"
        Image.new("RGB", (32, 18), "white").save(path)
        return [path]

    monkeypatch.setenv("BOX_AGENT_PPTX_RENDERER", "powerpoint")
    monkeypatch.delenv("BOX_AGENT_VISUAL_REVIEW_MODE", raising=False)
    monkeypatch.setattr(verify, "_powerpoint_pdf", export)
    monkeypatch.setattr(verify, "_raster_pages", raster)
    monkeypatch.setattr(verify, "executable", lambda name: name)
    monkeypatch.setattr(verify, "verify_pptx", lambda path: {
        "slides": 1, "chart_verification": [], "sha256": review.file_hash(path),
    })
    monkeypatch.setattr(verify, "pptx_text_pages", lambda _: [["产量 3"]])
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda *_, **__: ["产量 3"])

    pptx.write_bytes(b"original deck revision")
    verify.preview_pptx(pptx, legacy)
    pptx.write_bytes(b"edited deck revision")
    sha256 = review.file_hash(pptx)
    current = deck / "qa" / "previews" / f"pptx-{sha256[:12]}"
    verify.preview_pptx(pptx, current)
    return SimpleNamespace(
        deck=deck, pptx=pptx, legacy=legacy, current=current, digest=sha256,
        plan=publication_targets.publication_targets, review=review,
    )


def replace_manifest(revisions, transform):
    manifest_path = revisions.current / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    transform(manifest)
    revisions.review.save_json(manifest_path, manifest)
    pointer = revisions.deck / "qa" / "visual_review.json"
    record = json.loads(pointer.read_text(encoding="utf-8"))
    record["manifest_sha256"] = revisions.review.file_hash(manifest_path)
    revisions.review.save_json(pointer, record)


def test_publish_uses_pdf_from_the_second_preview_of_the_current_deck(revisions):
    versions = revisions
    old_pdf = versions.legacy / "presentation.pdf"
    latest_pdf = versions.current / "presentation.pdf"
    assert old_pdf.read_bytes() != latest_pdf.read_bytes()
    assert versions.review.current_preview(versions.pptx) == versions.current
    manifest_path = versions.current / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["pdf"] == {"file": "presentation.pdf", "sha256": versions.review.file_hash(latest_pdf)}
    assert manifest["source_sha256"] == versions.digest

    result = versions.plan(versions.deck, versions.digest)
    import hashlib
    pdf_sha = versions.review.file_hash(latest_pdf)
    delivery_key = hashlib.sha256(f"{versions.digest}:{pdf_sha}".encode("ascii")).hexdigest()
    pub_pptx = versions.deck / "deliveries" / delivery_key / "presentation.pptx"
    pub_pdf = versions.deck / "deliveries" / delivery_key / "presentation.pdf"

    assert result["publish_artifact_calls"] == [
        {"path": str(pub_pptx), "action": "publish"},
        {"path": str(pub_pdf), "action": "publish"},
    ]
    assert result["publication_evidence"] == {
        "pptx": {"path": str(pub_pptx), "sha256": versions.digest},
        "pdf": {"path": str(pub_pdf), "sha256": pdf_sha},
        "preview_manifest": {"path": str(manifest_path), "sha256": versions.review.file_hash(manifest_path)},
    }
    assert pub_pptx.read_bytes() == versions.pptx.read_bytes()
    assert pub_pdf.read_bytes() == latest_pdf.read_bytes()

    # Rerendering the same PPTX into a different PDF must create a new immutable delivery directory
    # and never overwrite the previously published PDF snapshot.
    alt_pdf_bytes = b"%PDF alternate renderer output"
    latest_pdf.write_bytes(alt_pdf_bytes)
    alt_pdf_sha = versions.review.file_hash(latest_pdf)
    replace_manifest(versions, lambda m: m["pdf"].update(sha256=alt_pdf_sha))
    result2 = versions.plan(versions.deck, versions.digest)
    pub_pdf2 = Path(result2["publication_evidence"]["pdf"]["path"])
    assert pub_pdf2 != pub_pdf
    assert pub_pdf2.read_bytes() == alt_pdf_bytes
    assert pub_pdf.read_bytes() == b"%PDF fixture for edited deck revision"


def test_publication_rejects_a_different_source_hash(revisions):
    with pytest.raises(ValueError, match="最终核验哈希不一致"):
        revisions.plan(revisions.deck, "0" * 64)

    replace_manifest(revisions, lambda manifest: manifest.update(source_sha256="0" * 64))
    with pytest.raises(ValueError, match="预览对应旧 PPTX"):
        revisions.plan(revisions.deck, revisions.digest)


def test_publication_rejects_stale_text_verification_in_current_manifest(revisions):
    replace_manifest(revisions, lambda manifest: manifest["text_verification"].update(source_sha256="0" * 64))

    with pytest.raises(ValueError, match="文字核验记录对应旧 PPTX"):
        revisions.plan(revisions.deck, revisions.digest)


def test_publication_refuses_an_externally_pointing_preview(revisions):
    pointer = revisions.deck / "qa" / "visual_review.json"
    record = json.loads(pointer.read_text(encoding="utf-8"))
    record["preview_directory"] = "../outside-preview"
    revisions.review.save_json(pointer, record)

    with pytest.raises(ValueError, match="预览目录必须位于任务目录内"):
        revisions.plan(revisions.deck, revisions.digest)


@pytest.mark.parametrize("artifact", ["pdf", "page"])
def test_publication_refuses_a_manifest_member_outside_the_preview(revisions, artifact):
    def escape(manifest):
        record = manifest["pdf"] if artifact == "pdf" else manifest["pages"][0]
        record["file"] = "../presentation.pdf"

    replace_manifest(revisions, escape)
    with pytest.raises(ValueError, match="预览清单"):
        revisions.plan(revisions.deck, revisions.digest)


def test_old_manifest_remains_usable_for_visual_review(revisions):
    replace_manifest(revisions, lambda manifest: manifest.pop("pdf"))

    plan = revisions.review.review_plan(revisions.pptx, revisions.current)
    assert plan["pptx_sha256"] == revisions.digest
    assert plan["observations"][0]["page"] == 1
    with pytest.raises(ValueError, match="缺少 PDF 哈希"):
        revisions.plan(revisions.deck, revisions.digest)


def test_publication_refuses_a_replaced_pdf_even_when_older_pdf_still_exists(revisions):
    latest = revisions.current / "presentation.pdf"
    latest.write_bytes((revisions.legacy / "presentation.pdf").read_bytes())

    with pytest.raises(ValueError, match="预览 PDF 已改变"):
        revisions.plan(revisions.deck, revisions.digest)


def test_publication_refuses_a_file_changed_after_manifest_validation(revisions, monkeypatch):
    validate = revisions.review._manifest

    def changed_after_validation(pptx, preview):
        manifest = validate(pptx, preview)
        (preview / "presentation.pdf").write_bytes(b"edited after validation")
        return manifest

    monkeypatch.setattr(revisions.review, "_manifest", changed_after_validation)
    with pytest.raises(ValueError, match="在核验期间已改变"):
        revisions.plan(revisions.deck, revisions.digest)


def test_publication_refuses_pptx_mutated_right_before_copy(revisions, monkeypatch):
    import shutil
    orig_copy2 = shutil.copy2

    def race_copy2(src, dst, *args, **kwargs):
        if Path(src) == revisions.pptx:
            Path(src).write_bytes(b"unreviewed concurrent rebuild bytes")
        return orig_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", race_copy2)
    with pytest.raises(ValueError, match="复制期间发生改变"):
        revisions.plan(revisions.deck, revisions.digest)


def test_static_html_only_publication_stages_verified_present_html_and_escapes_script(revisions):
    import zipfile
    import verify

    with zipfile.ZipFile(revisions.pptx, "w") as zf:
        zf.writestr(
            "ppt/slides/slide1.xml",
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<a:p><a:t>经营复盘 &lt;/script&gt;&lt;script&gt;window.__xss=1&lt;/script&gt;</a:t></a:p>"
            "</p:sld>",
        )
        zf.writestr(
            "ppt/notesSlides/notesSlide1.xml",
            '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:t>讲稿 &lt;/script&gt;</a:t></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
            "</p:notes>",
        )
    new_digest = revisions.review.file_hash(revisions.pptx)
    fresh_preview = revisions.deck / "qa" / "previews" / f"pptx-{new_digest[:12]}"
    verify.preview_pptx(revisions.pptx, fresh_preview)

    # Unbuilt content.json edits must NOT leak into present.html metadata
    (revisions.deck / "content.json").write_text(
        json.dumps(
            {"pages": [{"page": 1, "title": "UNBUILT_DRIFT_TITLE_999", "notes": ["UNBUILT_DRIFT_NOTE_999"]}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (revisions.deck / "task_pack.json").write_text(
        json.dumps(
            {
                "schema_version": "ppt_task_v2",
                "ppt_mode": "dsl",
                "choices": {"output": "static_html", "design_richness": "rich"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = revisions.plan(revisions.deck, new_digest)
    present = revisions.deck / "present.html"
    assert present.is_file()
    html_text = present.read_text(encoding="utf-8")
    assert "data:image/png;base64," in html_text
    assert "<script>window.__xss=1</script>" not in html_text
    assert "\\u003c/script\\u003e" in html_text
    assert "UNBUILT_DRIFT_TITLE_999" not in html_text
    assert "UNBUILT_DRIFT_NOTE_999" not in html_text
    assert "http://" not in html_text and "https://" not in html_text

    assert len(result["publish_artifact_calls"]) == 1
    pub_html = Path(result["publish_artifact_calls"][0]["path"])
    assert pub_html.name == "present.html"
    assert pub_html.parent.parent == revisions.deck / "deliveries"
    assert pub_html.read_bytes() == present.read_bytes()
    assert set(result["publication_evidence"]) == {"html", "preview_manifest"}


@pytest.mark.parametrize(
    "choices",
    [
        {"output": "html_and_pptx", "design_richness": "rich"},
        {"output": "static_html", "static_postprocess": ["pptx"], "design_richness": "rich"},
    ],
)
def test_same_revision_dual_html_and_pptx_publication_and_stale_guard(revisions, choices):
    (revisions.deck / "task_pack.json").write_text(
        json.dumps({"schema_version": "ppt_task_v2", "ppt_mode": "dsl", "choices": choices}, ensure_ascii=False),
        encoding="utf-8",
    )
    result = revisions.plan(revisions.deck, revisions.digest)
    calls = result["publish_artifact_calls"]
    assert [Path(c["path"]).name for c in calls] == ["present.html", "presentation.pptx", "presentation.pdf"]
    evidence = result["publication_evidence"]
    assert set(evidence) == {"html", "pptx", "pdf", "preview_manifest"}
    assert evidence["pptx"]["sha256"] == revisions.digest
    receipt = json.loads((revisions.deck / "qa" / "static-html.json").read_text(encoding="utf-8"))
    assert receipt["source_pptx_sha256"] == revisions.digest
    assert Path(evidence["html"]["path"]).read_bytes() == (revisions.deck / "present.html").read_bytes()
    assert Path(evidence["pptx"]["path"]).read_bytes() == revisions.pptx.read_bytes()

    # Mutating presentation.pptx without re-previewing must refuse stale dual publication
    orig_bytes = revisions.pptx.read_bytes()
    try:
        revisions.pptx.write_bytes(b"newer unpreviewed pptx revision")
        new_sha = revisions.review.file_hash(revisions.pptx)
        with pytest.raises(ValueError, match="预览对应旧 PPTX"):
            revisions.plan(revisions.deck, new_sha)
    finally:
        revisions.pptx.write_bytes(orig_bytes)
