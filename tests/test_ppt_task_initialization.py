"""Task preparation uses the actual workspace and never fabricates source facts."""
import importlib.util
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

SCRIPT = (Path(__file__).resolve().parents[1] /
          "box_agent/skills/presentation-design/skills/sn-ppt-design-entry/scripts/init_task.py")
spec = importlib.util.spec_from_file_location("ppt_task_initialization", SCRIPT)
task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(task)


def test_preparation_copies_inputs_and_publishes_one_task_without_inventing_outline(tmp_path):
    source = tmp_path / "中文预测.csv"
    source.write_text("month,value\n11,105\n", encoding="utf-8")
    from PIL import Image
    image = tmp_path / 'reference.png'
    Image.new('RGB', (2, 2), 'white').save(image)
    result = task.init_task(tmp_path, topic="forecast", pages=10, query="核对本次预测", audience="经营团队",
                            depth="draft", richness="restrained", sources=[Path(source.name), image])
    deck = Path(result['deck_dir'])
    pack = json.loads((deck / 'task_pack.json').read_text(encoding='utf-8'))
    info = json.loads((deck / 'info_pack.json').read_text(encoding='utf-8'))
    assert pack['deck_dir'] == str(deck) and pack['workspace_root'] == str(tmp_path.resolve())
    assert Path(pack['request']['source_files'][0]).read_bytes() == source.read_bytes()
    assert pack['params']['page_count'] == 10 and pack['state']['research']['required'] is False
    assert pack['task_contract']['authoring_mode'] == 'semantic-pages-v1'
    assert info['document_digest']['key_points'] == [] and info['research_report'] is None
    assert info['user_assets']['reference_images'] == [str(deck / 'inputs/reference.png')]
    assert info['user_assets']['reference_docs'] == [str(deck / 'inputs' / source.name)]
    assert not (deck / 'outline.md').exists()
    assert not list((tmp_path / 'ppt_decks').glob('.prepare-*'))


def test_initialization_reports_published_task_when_temporary_cleanup_is_protected(tmp_path, monkeypatch):
    original_rmtree = shutil.rmtree

    def deny_stage_cleanup(path, *args, **kwargs):
        if Path(path).name.startswith(".prepare-"):
            raise PermissionError("CHAT_REFERENCE_PROTECTED: retention scan incomplete")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", deny_stage_cleanup)
    result = task.init_task(tmp_path, topic="forecast", pages=1, query="保留任务", audience="经营团队")
    assert Path(result["task_pack"]).is_file()
    assert Path(result["info_pack"]).is_file()
    warning, = result["cleanup_warnings"]
    assert warning["code"] == "CHAT_REFERENCE_PROTECTED"
    stage = Path(warning["directory"])
    assert stage.is_dir() and stage.name.startswith(".prepare-")


def deny_preparation_move(monkeypatch):
    rename = Path.rename

    def guarded(path, target):
        if path.name == "deck" and path.parent.name.startswith(".prepare-"):
            raise PermissionError("CHAT_REFERENCE_PROTECTED: retention scan incomplete")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", guarded)


def test_initialization_publishes_verified_copy_and_preserves_move_protected_stage(tmp_path, monkeypatch):
    fixture = tmp_path / "inputs.csv"
    fixture.write_bytes(b"series,value\r\nA,3\r\n")
    deny_preparation_move(monkeypatch)
    result = task.init_task(tmp_path, topic="forecast", pages=1, query="保留原始输入", audience="运营组",
                            sources=[fixture])
    warning, = result["publication_warnings"]
    deck, retained = Path(result["deck_dir"]), Path(warning["retained_source"])
    assert warning["code"] == "CHAT_REFERENCE_PROTECTED" and warning["action"] == "verified_copy"
    assert Path(warning["destination"]) == deck and retained.is_dir()
    for relative in ("task_pack.json", "info_pack.json", "inputs/inputs.csv"):
        assert (retained / relative).read_bytes() == (deck / relative).read_bytes()
    assert (deck / "inputs/inputs.csv").read_bytes() == fixture.read_bytes()


def test_failed_task_publication_copy_does_not_commit_or_remove_the_stage(tmp_path, monkeypatch):
    deny_preparation_move(monkeypatch)
    normal_copy = shutil.copyfileobj

    def fail_info_copy(source, target, *args, **kwargs):
        if Path(target.name).name == "info_pack.json":
            raise OSError("destination copy failed")
        return normal_copy(source, target, *args, **kwargs)

    monkeypatch.setattr(shutil, "copyfileobj", fail_info_copy)
    with pytest.raises(OSError, match="destination copy failed"):
        task.init_task(tmp_path, topic="forecast", pages=1, query="保留稿源", audience="运营组")
    parent = tmp_path / "ppt_decks"
    partial, = parent.glob("forecast_*")
    retained, = parent.glob(".prepare-*/deck")
    assert not (partial / "task_pack.json").exists()
    assert (retained / "task_pack.json").is_file()


def test_initialization_preserves_an_existing_destination(tmp_path, monkeypatch):
    monkeypatch.setattr(task, "uuid4", lambda: SimpleNamespace(hex="12345678"))
    deny_preparation_move(monkeypatch)
    deck = tmp_path / "ppt_decks" / "forecast_12345678"
    deck.mkdir(parents=True)
    prior = deck / "task_pack.json"
    prior.write_bytes(b"prior task data")
    with pytest.raises(FileExistsError, match="already exists"):
        task.init_task(tmp_path, topic="forecast", pages=1, query="保留原有任务", audience="运营组")
    assert tuple(deck.iterdir()) == (prior,)
    assert prior.read_bytes() == b"prior task data"


@pytest.mark.parametrize(
    "options, expected_depth, expected_richness, expected_image_source",
    [
        ([], "standard", "rich", "auto"),
        (["--depth", "draft", "--richness", "restrained", "--image-source", "provided"],
         "draft", "restrained", "provided"),
        (["--image-source", "none"], "standard", "rich", "none"),
    ],
)
def test_init_cli_keeps_visual_defaults_and_user_constraints(
    tmp_path, options, expected_depth, expected_richness, expected_image_source
):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--topic", "example", "--pages", "3",
         "--query", "Build a presentation", "--audience", "Visitors", *options],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    paths = json.loads(result.stdout)
    pack = json.loads(Path(paths["task_pack"]).read_text(encoding="utf-8"))
    assert pack["choices"]["execution_depth"] == expected_depth
    assert pack["choices"]["design_richness"] == expected_richness
    assert pack["params"]["image_source"] == expected_image_source
    assert pack["task_contract"]["title_policy"] == "compact-v1"
    assert "locked_title_sha256" not in pack["task_contract"]
    assert not (Path(paths["deck_dir"]) / "visual-plan.json").exists()
    assert not (Path(paths["deck_dir"]) / "assets" / "sources.json").exists()


def test_init_cli_hashes_an_explicit_locked_title_verbatim(tmp_path):
    title = "青屿装配中心：年度生产计划与订单承诺管理办法审议稿"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--topic", "example", "--pages", "3",
         "--query", "保留原题", "--audience", "Visitors", "--locked-title", f"2:{title}"],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    paths = json.loads(result.stdout)
    pack = json.loads(Path(paths["task_pack"]).read_text(encoding="utf-8"))
    assert pack["task_contract"]["locked_title_sha256"] == {
        "2": sha256(title.encode("utf-8")).hexdigest(),
    }


@pytest.mark.parametrize("locks", [["2:原题"], ["1:原题", "1:新题"], ["1:原题\n续行"]])
def test_invalid_locked_title_arguments_leave_workspace_untouched(tmp_path, locks):
    with pytest.raises(ValueError, match="锁定"):
        task.init_task(tmp_path, topic="example", pages=1, query="任务", audience="受众",
                       locked_titles=locks)
    assert not (tmp_path / "ppt_decks").exists()


def test_unsupported_image_source_leaves_workspace_untouched(tmp_path):
    with pytest.raises(ValueError, match="图片来源"):
        task.init_task(tmp_path, topic="example", pages=1, query="任务", audience="受众",
                       image_source="unknown")
    assert not (tmp_path / "ppt_decks").exists()


def test_invalid_or_outside_sources_leave_existing_task_and_inputs_untouched(tmp_path):
    workspace = tmp_path / 'workspace'; workspace.mkdir()
    outside = tmp_path / 'outside.md'; outside.write_text('untouched', encoding='utf-8')
    with pytest.raises(ValueError, match='本工作区'):
        task.init_task(workspace, topic='example', pages=1, query='任务', audience='受众', sources=[outside])
    assert outside.read_text(encoding='utf-8') == 'untouched'
    assert not (workspace / 'ppt_decks').exists()
    with pytest.raises(ValueError):
        task.init_task(workspace, topic='../escape', pages=1, query='任务', audience='受众')


def test_copy_failure_never_exposes_an_incomplete_task(tmp_path, monkeypatch):
    source = tmp_path / 'source.md'; source.write_text('source', encoding='utf-8')
    def fail(*_):
        raise OSError('disk unavailable')
    monkeypatch.setattr(task.shutil, 'copyfile', fail)
    with pytest.raises(OSError):
        task.init_task(tmp_path, topic='example', pages=1, query='任务', audience='受众', sources=[source])
    assert list((tmp_path / 'ppt_decks').iterdir()) == []


@pytest.mark.skipif(os.name != 'nt', reason='Windows drive-relative root semantics')
def test_windows_root_without_drive_is_rejected_before_resolving_to_another_directory():
    with pytest.raises(ValueError, match='实际盘符'):
        task.init_task(Path('/workspace'), topic='example', pages=1, query='任务', audience='受众')
