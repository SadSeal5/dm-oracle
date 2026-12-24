"""`port` reports the files and tgui windows a ported symbol names and the target lacks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

runner = CliRunner()

_LASER = "/obj/machinery/laser"
_WINDOWS = "tgui/packages/tgui/interfaces"


def _run(tmp_path: Path, source: dict[str, str], target: dict[str, str], *options: str, symbol: str = _LASER) -> str:
    """*source* and *target* map each file of the two repositories to its content."""
    roots = []
    for name, files in (("source", source), ("target", target)):
        root = tmp_path / name
        for path, text in ({"code/a.dm": "/obj\n"} | files).items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text, encoding="utf-8")
        run_index(RepoPaths.discover(root), quiet=True)
        roots.append(root)
    res = runner.invoke(
        app, ["-r", str(roots[1]), "port", symbol, "--from", str(roots[0]), "--no-source", *options]
    )
    assert res.exit_code == 0, res.output
    return res.stdout


def _files(tmp_path: Path, code: str, source: dict[str, str], target: dict[str, str]) -> list[dict]:
    return json.loads(_run(tmp_path, {"code/a.dm": code} | source, target, "--json"))["missing_files"]


def _windows(tmp_path: Path, code: str, source: dict[str, str], target: dict[str, str]) -> list[dict]:
    text = _run(tmp_path, {"code/a.dm": code} | source, {f"{_WINDOWS}/Other.tsx": ""} | target, "--json")
    return json.loads(text)["tgui_windows"]


def _missing(path: str, here: str = "", identical: bool = False) -> dict:
    return {"path": path, "here": here, "identical": identical}


def test_a_file_in_a_var_or_a_body_is_reported(tmp_path: Path) -> None:
    code = (
        f"{_LASER}\n\ticon = 'icons/laser.dmi'\n\tvar/shared = 'icons/shared.dmi'\n"
        f"{_LASER}/proc/fire()\n\tplaysound(src, 'sound/fire.ogg', 50)\n"
    )
    source = {"icons/laser.dmi": "a", "icons/shared.dmi": "b", "sound/fire.ogg": "c"}
    target = {"icons/shared.dmi": "other", "sound/none.ogg": "d"}

    assert _files(tmp_path, code, source, target) == [_missing("icons/laser.dmi"), _missing("sound/fire.ogg")]


def test_a_path_in_a_normal_string_counts_when_the_source_has_the_file(tmp_path: Path) -> None:
    code = f'{_LASER}\n\tvar/map = "maps/a.dmm"\n\tvar/text = "maps/none.dmm"\n'

    assert _files(tmp_path, code, {"maps/a.dmm": "a"}, {"maps/b.dmm": "b"}) == [_missing("maps/a.dmm")]


def test_a_path_in_a_comment_is_not_used(tmp_path: Path) -> None:
    code = f"{_LASER}\n\t// don't use 'icons/a.dmi'\n\t/* 'icons/a.dmi' */\n\tvar/x = 1\n"

    assert _files(tmp_path, code, {"icons/a.dmi": "a"}, {"icons/b.dmi": "b"}) == []


def test_a_file_a_missing_macro_names_is_reported(tmp_path: Path) -> None:
    code = f"#define BEAM_ICON 'icons/beam.dmi'\n{_LASER}/proc/fire()\n\treturn BEAM_ICON\n"

    assert _files(tmp_path, code, {"icons/beam.dmi": "a"}, {"icons/b.dmi": "b"}) == [_missing("icons/beam.dmi")]


@pytest.mark.parametrize(
    ("target", "here", "identical"),
    [
        ({"icons/obj/laser.dmi": "same"}, "icons/obj/laser.dmi", True),
        ({"icons/obj/beam.dmi": "same"}, "icons/obj/beam.dmi", True),
        ({"icons/obj/laser.dmi": "redrawn"}, "icons/obj/laser.dmi", False),
        ({"icons/a/laser.dmi": "one", "icons/b/laser.dmi": "two"}, "", False),
        ({"icons/a/laser.dmi": "one", "icons/b/other.dmi": "same"}, "icons/b/other.dmi", True),
    ],
)
def test_the_place_the_file_moved_to_is_named(
    tmp_path: Path, target: dict[str, str], here: str, identical: bool
) -> None:
    code = f"{_LASER}\n\ticon = 'icons/laser.dmi'\n"

    assert _files(tmp_path, code, {"icons/laser.dmi": "same"}, target) == [
        _missing("icons/laser.dmi", here, identical)
    ]


def test_a_target_without_the_folder_is_a_partial_checkout(tmp_path: Path) -> None:
    code = f"{_LASER}\n\ticon = 'icons/laser.dmi'\n"

    assert _files(tmp_path, code, {"icons/laser.dmi": "a"}, {}) == []


_OPENS = f'{_LASER}/proc/open(mob/user, datum/tgui/ui)\n\tui = new(user, src, "Laser", name)\n'


@pytest.mark.parametrize("file", ["Laser.tsx", "Laser.jsx", "Laser/index.tsx"])
def test_a_window_the_target_lacks_is_reported(tmp_path: Path, file: str) -> None:
    name = "Laser" if "/" in file else file

    assert _windows(tmp_path, _OPENS, {f"{_WINDOWS}/{file}": "a"}, {}) == [
        {"name": "Laser", "file": f"{_WINDOWS}/{name}", "differs": False}
    ]


def test_a_window_named_in_a_var_is_reported(tmp_path: Path) -> None:
    code = f'{_LASER}\n\tvar/tgui_id = "Laser"\n\tname = "Other"\n'

    (window,) = _windows(tmp_path, code, {f"{_WINDOWS}/Laser.tsx": "a", f"{_WINDOWS}/Other.tsx": "a"}, {})
    assert window["name"] == "Laser"


@pytest.mark.parametrize(
    ("source", "target", "differs"),
    [
        ({"Laser.tsx": "a\n"}, {"Laser.tsx": "b\n"}, True),
        ({"Laser.jsx": "a\n"}, {"Laser.jsx": "a\n"}, False),
        ({"Laser/index.tsx": "a", "Laser/Beam.tsx": "b"}, {"Laser/index.tsx": "a", "Laser/Beam.tsx": "c"}, True),
        ({"Laser/index.tsx": "a", "Laser/Beam.tsx": "b"}, {"Laser/index.tsx": "a", "Laser/Beam.tsx": "b"}, False),
    ],
)
def test_a_window_both_have_is_reported_only_when_it_differs(
    tmp_path: Path, source: dict[str, str], target: dict[str, str], differs: bool
) -> None:
    found = _windows(
        tmp_path,
        _OPENS,
        {f"{_WINDOWS}/{path}": text for path, text in source.items()},
        {f"{_WINDOWS}/{path}": text for path, text in target.items()},
    )

    assert [window["differs"] for window in found] == ([True] if differs else [])


def test_the_text_report_lists_files_and_windows(tmp_path: Path) -> None:
    text = _run(
        tmp_path,
        {
            "code/a.dm": f"{_LASER}\n\ticon = 'icons/laser.dmi'\n{_OPENS}",
            "icons/laser.dmi": "a",
            f"{_WINDOWS}/Laser.tsx": "a",
        },
        {"icons/obj/laser.dmi": "a", f"{_WINDOWS}/Laser.tsx": "b"},
    )

    flat = " ".join(text.split())
    assert "missing files 1 not in target: icons/laser.dmi (same content: icons/obj/laser.dmi)" in flat
    assert f"tgui windows 1 to bring along or compare: Laser (differs, {_WINDOWS}/Laser.tsx)" in flat
