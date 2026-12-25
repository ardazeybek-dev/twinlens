"""Safety guarantees of apply/undo, the CLI, config loading and the HTML report."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from twinlens import plan as plan_module
from twinlens.cli import main
from twinlens.config import Config, load_config, parse_dotenv
from twinlens.demo import generate
from twinlens.plan import (
    PLAN_FORMAT,
    ApplyReport,
    execute,
    prepare,
    quarantine_path,
    undo,
    write_json,
)
from twinlens.scanner import discover


@pytest.fixture()
def library(tmp_path: Path) -> Path:
    root = tmp_path / "photos"
    generate(root, scenes=3, singles=2)
    return root


def _run(capsys, *argv: str) -> tuple[int, str]:
    code = main(list(argv))
    return code, capsys.readouterr().out


def test_scan_apply_undo_roundtrip(library, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = sorted(p.relative_to(library) for p in library.rglob("*") if p.is_file())

    code, out = _run(capsys, "scan", str(library), "--no-cache", "-w", "1")
    assert code == 0 and "twin groups" in out
    report = tmp_path / "twinlens-report"
    html = (report / "index.html").read_text(encoding="utf-8")
    assert "data:image/jpeg;base64," in html and "__TWINLENS_DATA__" not in html
    plan = json.loads((report / "plan.json").read_text(encoding="utf-8"))
    removals = [r["path"] for c in plan["clusters"] for r in c["remove"]]
    assert removals

    code, out = _run(capsys, "apply", str(report / "plan.json"))
    assert code == 0 and "dry run" in out
    assert all(Path(p).exists() for p in removals)  # dry run changed nothing

    code, out = _run(capsys, "apply", str(report / "plan.json"), "--yes")
    assert code == 0
    assert not any(Path(p).exists() for p in removals)
    for c in plan["clusters"]:  # every group still has its keeper
        assert all(Path(k).exists() for k in c["keep"])

    code, out = _run(capsys, "undo")
    assert code == 0 and f"restored {len(removals)} files" in out
    after = sorted(p.relative_to(library) for p in library.rglob("*") if p.is_file())
    assert after == before


def test_apply_refuses_changed_files(library, tmp_path):
    victim = next(library.rglob("*.png"))
    keeper = next(library.rglob("*.jpg"))
    plan = {"format": PLAN_FORMAT, "clusters": [{
        "id": 1, "keep": [str(keeper)],
        "remove": [{"path": str(victim), "size": victim.stat().st_size, "sha": "0" * 32}],
    }]}
    report = prepare(plan, tmp_path / "q")
    assert not report.moves
    assert "changed since the scan" in report.skipped[0][1]


def test_apply_never_removes_the_last_copy(library, tmp_path):
    a, b = sorted(library.rglob("*.jpg"))[:2]
    plan = {"format": PLAN_FORMAT, "clusters": [{
        "id": 1, "keep": [],
        "remove": [{"path": str(p), "size": p.stat().st_size, "sha": ""} for p in (a, b)],
    }]}
    report = prepare(plan, tmp_path / "q")
    assert not report.moves and len(report.skipped) == 2


def test_undo_does_not_overwrite(library, tmp_path):
    keeper, victim = sorted(library.rglob("*.jpg"))[:2]
    plan = {"format": PLAN_FORMAT, "clusters": [{
        "id": 1, "keep": [str(keeper)],
        "remove": [{"path": str(victim), "size": victim.stat().st_size, "sha": ""}],
    }]}
    manifest = execute(prepare(plan, tmp_path / "q"), tmp_path / "q")
    shutil.copy2(keeper, victim)  # someone put a new file at the original path
    result = undo(manifest)
    assert not result.restored and result.skipped


def test_quarantine_path_mirrors_absolute_paths(tmp_path):
    src = (tmp_path / "Pictures" / "a.jpg").resolve()
    target = quarantine_path(tmp_path / "q", src)
    assert target.name == "a.jpg" and target.parent.name == "Pictures"
    assert str(target).startswith(str(tmp_path / "q"))


def test_parse_dotenv():
    text = """
    # comment
    TWINLENS_THRESHOLD=12
    export TWINLENS_WORKERS = 3
    TWINLENS_REPORT_DIR="my report"
    TWINLENS_CACHE=c.sqlite # trailing comment
    broken line
    """
    assert parse_dotenv(text) == {
        "TWINLENS_THRESHOLD": "12",
        "TWINLENS_WORKERS": "3",
        "TWINLENS_REPORT_DIR": "my report",
        "TWINLENS_CACHE": "c.sqlite",
    }


def test_config_precedence(tmp_path):
    (tmp_path / ".env").write_text("TWINLENS_THRESHOLD=12\nTWINLENS_THUMB_SIZE=200\n", encoding="utf-8")
    cfg = load_config(tmp_path, environ={"TWINLENS_THRESHOLD": "7"})
    assert cfg.threshold == 7 and cfg.thumb_size == 200
    assert cfg.with_overrides(threshold=3, workers=None).threshold == 3


def test_config_validation(tmp_path):
    with pytest.raises(ValueError):
        Config(threshold=99)
    with pytest.raises(ValueError, match="TWINLENS_WORKERS"):
        load_config(tmp_path, environ={"TWINLENS_WORKERS": "many"})


def test_report_escapes_script_breakers(tmp_path):
    from twinlens.report import render_html

    html = render_html({"version": "x", "summary": {}, "plan": {}, "clusters": [], "evil": "</script><b>"})
    assert "</script><b>" not in html


def test_display_path_hides_home():
    from twinlens.cli import display_path

    shown = display_path(Path.home() / "Pictures" / "2024")
    assert shown.startswith("~") and Path.home().name not in shown


def test_full_disk_keeps_the_previous_manifest(tmp_path, monkeypatch):
    manifest = tmp_path / "manifest.json"
    write_json(manifest, {"moves": [1]})

    def disk_full(self, text, **kwargs):
        with open(self, "w", encoding="utf-8") as f:
            f.write(text[:3])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", disk_full)
    with pytest.raises(OSError, match="No space"):
        write_json(manifest, {"moves": [1, 2]})
    assert json.loads(manifest.read_text(encoding="utf-8")) == {"moves": [1]}


def test_two_applies_in_the_same_second_do_not_share_a_manifest(tmp_path):
    first = execute(ApplyReport(), tmp_path / "q")
    second = execute(ApplyReport(), tmp_path / "q")
    assert first.parent != second.parent and first.is_file() and second.is_file()


def test_links_to_photos_are_not_scanned(library):
    photo = next(library.rglob("*.jpg"))
    link = library / "a-link.jpg"
    try:
        link.symlink_to(photo)
    except OSError:
        pytest.skip("creating links needs a privilege on this machine")
    found = list(discover([library]))
    assert photo.resolve() in found and link not in found


@pytest.mark.parametrize("writes_before_full", [0, 1, 2, 3])
def test_full_disk_never_hides_a_moved_photo(tmp_path, monkeypatch, writes_before_full):
    photos = []
    for name in ("keep", "a", "b", "c"):
        photo = tmp_path / "photos" / f"{name}.jpg"
        photo.parent.mkdir(exist_ok=True)
        photo.write_bytes(name.encode() * 50)
        photos.append(photo)
    plan = {"format": PLAN_FORMAT, "clusters": [{
        "id": 1, "keep": [str(photos[0])],
        "remove": [{"path": str(p), "size": p.stat().st_size} for p in photos[1:]],
    }]}
    writes = 0

    def write_until_full(path, data):
        nonlocal writes
        if writes == writes_before_full:
            raise OSError(28, "No space left on device")
        writes += 1
        write_json(path, data)

    monkeypatch.setattr(plan_module, "write_json", write_until_full)
    with pytest.raises(OSError):
        execute(prepare(plan, tmp_path / "q"), tmp_path / "q")
    monkeypatch.undo()

    for manifest in (tmp_path / "q").rglob("manifest.json"):
        report = undo(manifest)
        assert not report.skipped
        assert json.loads(manifest.read_text(encoding="utf-8"))["moves"] == []
    assert all(p.read_bytes() == p.stem.encode() * 50 for p in photos)


def test_a_second_name_of_a_photo_is_not_a_copy(library):
    photo = next(library.rglob("*.jpg"))
    before = list(discover([library]))
    os.link(photo, library / "zz-hard-link.jpg")
    assert len(list(discover([library]))) == len(before)


def test_links_to_folders_are_not_entered(library):
    before = list(discover([library]))
    loop = library / "loop"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(loop), str(library)], check=True)
    else:
        loop.symlink_to(library, target_is_directory=True)
    try:
        assert list(discover([library])) == before
    finally:
        loop.rmdir() if os.name == "nt" else loop.unlink()


def test_the_only_original_is_never_moved(tmp_path):
    """A plan written by an older version may list one photo under two names."""
    photo, other_name = tmp_path / "a.jpg", tmp_path / "b.jpg"
    photo.write_bytes(b"x" * 50)
    os.link(photo, other_name)
    plan = {"format": PLAN_FORMAT, "clusters": [{
        "id": 1, "keep": [str(photo)],
        "remove": [{"path": str(other_name), "size": 50, "sha": ""}],
    }]}
    report = prepare(plan, tmp_path / "q")
    assert not report.moves
    assert "not a copy" in report.skipped[0][1]
