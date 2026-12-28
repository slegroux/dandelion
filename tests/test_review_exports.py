"""Exports, blog posts and library builds: defects found in the December 2026 review."""
import json
import re

import pytest
from starlette.testclient import TestClient

from dandelion import app, blog, export_nb, nbdev_export as nx
from dandelion.client import Msg, _InMemoryBackend


def _nb(*sources):
    return json.dumps({"cells": [{"cell_type": "code", "source": s} for s in sources]})


@pytest.mark.parametrize("name", ["学习/注意力", "café “quoted”", 'a"b\\c', "🚀"])
def test_any_dialog_name_can_be_downloaded(monkeypatch, name):
    b = _InMemoryBackend()
    b.add(name, "x", "note")
    monkeypatch.setitem(app.STATE, "backend", b)
    r = TestClient(app.app).get("/dialog/export/ipynb", params={"dialog": name})
    assert r.status_code == 200
    from urllib.parse import unquote
    sent = r.headers["content-disposition"]
    assert unquote(sent.split("filename*=UTF-8''")[1]) == name.replace("/", "-") + ".ipynb"
    assert re.search(r'filename="[ !#-\[\]-~]+";', sent)


def test_building_a_library_leaves_your_own_notebooks(tmp_path, monkeypatch):
    monkeypatch.setenv("DANDELION_NBDEV_SCAFFOLD", "0")
    monkeypatch.setattr(nx, "run_nbdev", lambda dest: (True, ""))
    b = _InMemoryBackend()
    b.add("d", "#| export lib:one\nx = 1", "code")
    two = b.add("d", "#| export lib:two\ny = 1", "code")
    nx.build_library(b, "lib", str(tmp_path))
    mine = tmp_path / "nbs" / "mine.ipynb"
    mine.write_text(_nb("#| default_exp mine", "#| export\ndef f(): ..."))
    b.delete("d", two.id)
    res = nx.build_library(b, "lib", str(tmp_path))
    assert res["pruned"] == ["nbs/two.ipynb"] and mine.exists()
    b.add("d", "#| export lib:mine\nz = 1", "code")
    before = mine.read_text()
    with pytest.raises(ValueError, match="did not write"):
        nx.build_library(b, "lib", str(tmp_path))
    assert mine.read_text() == before


SVG = ('<?xml version="1.0"?>\n<!DOCTYPE svg PUBLIC "a" "b">\n<svg viewBox="0 0 9 9">'
       '<defs><path id="m" d="M0 0"/><clipPath id="c"><rect width="9" height="9"/></clipPath>'
       '<linearGradient id="g" gradientUnits="userSpaceOnUse"><stop offset="0"/></linearGradient></defs>'
       '<g clip-path="url(#c)" onclick="evil()"><use xlink:href="#m" x="1"/>'
       '<use href="https://evil.example/x.svg#m"/></g>'
       '<rect fill="url(https://evil.example/t)" mask="url(#m)"/><script>evil()</script></svg>')


def test_a_cleaned_svg_still_draws():
    out = blog._sanitize(SVG)
    for kept in ('viewBox="0 0 9 9"', "<clipPath", 'clip-path="url(#c)"', "<linearGradient",
                 'gradientUnits="userSpaceOnUse"', 'xlink:href="#m"', 'mask="url(#m)"'):
        assert kept in out, kept
    assert "evil" not in out and "DOCTYPE" not in out and "?xml" not in out


def test_a_matplotlib_svg_keeps_its_clips_markers_and_text():
    plt = pytest.importorskip("matplotlib.pyplot")
    import io
    buf = io.StringIO()
    fig, ax = plt.subplots()
    ax.plot([1, 2, 3], marker="o")
    ax.set_title("t")
    fig.savefig(buf, format="svg")
    plt.close(fig)
    raw, out = buf.getvalue(), blog._sanitize(buf.getvalue())
    for what in ("<clipPath", "<use ", "xlink:href=\"#", "clip-path=", "viewBox="):
        assert out.count(what) == raw.count(what) > 0, what


def test_a_notebook_export_has_every_output():
    m = Msg("_a", "code", "x", output="o")
    m.rich = [{"type": "image/svg+xml", "data": "<svg></svg>"}, {"type": "audio/wav", "data": "QUJD"},
              {"type": "text/html", "data": "<b>t</b>"}, {"type": "image/png", "data": "QUJD"}]
    outs = export_nb.to_ipynb([m])["cells"][0]["outputs"]
    assert [next(iter(o.get("data", {"stream": 0}))) for o in outs] == \
        ["stream", "image/svg+xml", "text/html", "text/html", "image/png"]
    assert "<audio" in outs[2]["data"]["text/html"][0]


def test_markdown_export_keeps_fences_tables_and_vector_plots():
    code = Msg("_a", "code", 's = """\n```\n"""', output="````")
    code.rich = [{"type": "text/html", "data": "<table>\n\n<tr><td>7</td></tr></table><script>x</script>"},
                 {"type": "image/svg+xml", "data": '<svg viewBox="0 0 1 1"></svg>'}]
    md = export_nb.to_markdown([code])
    assert md.startswith('````python\ns = """\n```\n"""\n````\n\n`````\n````\n`````\n')
    assert "<td>7</td>" in md and "<script" not in md and "\n\n<tr>" not in md
    import base64
    data = re.search(r"data:image/svg\+xml;base64,([\w+/=]+)\)", md)[1]
    assert b"viewBox" in base64.b64decode(data)


def test_a_first_build_keeps_what_is_in_the_folder(tmp_path, monkeypatch):
    from dandelion import nbdev_export as ne
    from dandelion.client import _InMemoryBackend
    monkeypatch.setenv("DANDELION_NBDEV_SCAFFOLD", "0")
    monkeypatch.setattr(ne, "run_nbdev", lambda dest: (True, ""))
    b = _InMemoryBackend()
    b.add("d", "#| export lib:my mod\nx = 1", "code")
    (tmp_path / "nbs").mkdir()
    (tmp_path / "nbs/index.ipynb").write_text("my index")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'mine'\n")
    with pytest.raises(ValueError, match="pyproject"):
        ne.build_library(b, "lib", str(tmp_path))
    assert "mine" in (tmp_path / "pyproject.toml").read_text()
    (tmp_path / "pyproject.toml").unlink()
    for _ in range(2):                                       # a module name with a space rebuilds
        ne.build_library(b, "lib", str(tmp_path))
    assert (tmp_path / "nbs/index.ipynb").read_text() == "my index"
    assert "default_exp my_mod" in (tmp_path / "nbs/my_mod.ipynb").read_text()


@pytest.mark.parametrize("value, stays", [
    ("url(#a)", True), ("url('#a') luminance", True), ("url(#a) url(http://evil.example/x)", False),
    ("image-set('http://evil.example/x' 1x)", False), (r"u\72l(http://evil.example/x)", False)])
def test_svg_references_stay_in_the_picture(value, stays):
    from dandelion.blog import _sanitize
    out = _sanitize(f'<svg><rect mask="{value}" width="1"></rect></svg>')
    assert ("mask" in out) is stays and "evil" not in out
