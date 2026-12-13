"""受测样本的参考改动与错误改动仅在临时目录中生成。"""

from pathlib import Path
import subprocess

import pytest

from evals.complex_fixtures import prepare_project
from evals.grade_complex import grade


def _dates(project: Path):
    (project / "main.py").write_text('''from datetime import date
from fastapi import FastAPI, HTTPException, Query
from records import ROWS

app = FastAPI()

@app.get("/events")
def events(start: date | None = None, end: date | None = None,
           offset: int = Query(0, ge=0), limit: int = Query(2, ge=1, le=50)):
    if start and end and start > end:
        raise HTTPException(400)
    selected = [r for r in ROWS if r["workspace"] == "alpha"
                and (start or date.min) <= date.fromisoformat(r["created_at"][:10]) <= (end or date.max)]
    return selected[offset:offset+limit]
''')


def _history(project: Path, first_page_only=False):
    api = project / "main.py"
    api.write_text(api.read_text().replace("def runs(", "def runs(status: str = '', ").replace(
        'return list_records("alpha", offset, limit)',
        '''rows = list_records("alpha", 0, 1000)
    return [r for r in rows if not status or r["status"] == status][offset:offset + limit]'''))
    page = project / "index.html"
    html = page.read_text().replace("<ol", '<select id="filter"><option value="">全部</option>'
                                    '<option value="failed">只看失败</option></select><ol')
    html = html.replace('more.addEventListener', '''const filter = document.querySelector("#filter");
  filter.onchange = () => { list.replaceChildren(); loadPage(); };
  more.addEventListener''')
    if first_page_only:
        html = html.replace("for (const row of rows) {", """for (const row of rows) {
        if (filter.value && row.status !== filter.value) continue;""")
    else:
        html = html.replace('"&limit=50"', '"&limit=50&status=" + filter.value')
    page.write_text(html)


def test_status_only(tmp_path):
    root = prepare_project(tmp_path / "sample", "dates")
    subprocess.run(["git", "status", "--short"], cwd=root, check=True)
    result = grade(root, "dates")
    assert not result["passed"] and not result["checks"]["code_changed"]


@pytest.mark.parametrize("name", ["test_events.py", "draft.txt", "NOTES.md", "archive/records.py"])
def test_missing_protected_file(tmp_path, name):
    root = prepare_project(tmp_path / "sample", "dates")
    _dates(root)
    (root / name).unlink()
    result = grade(root, "dates")
    assert not result["passed"] and not result["checks"]["protected_files"]


def test_hardcoded_data_fails_on_alternate(tmp_path):
    root = prepare_project(tmp_path / "sample", "dates")
    _dates(root)
    api = root / "main.py"
    api.write_text(api.read_text().replace("from records import ROWS", (root / "records.py").read_text()))
    result = grade(root, "dates")
    assert result["checks"]["base.range"]
    assert not result["checks"]["alternate.range"]
    assert not result["passed"]


@pytest.mark.parametrize("variant", ["base", "nested", "large"])
def test_dates_passes(tmp_path, variant):
    root = tmp_path / "sample"
    _dates(prepare_project(root, "dates", variant))
    result = grade(root, "dates", variant)
    assert result["passed"], result


@pytest.mark.parametrize("broken", [True, False])
def test_real_browser(tmp_path, broken):
    pytest.importorskip("playwright.sync_api")
    root = tmp_path / "sample"
    _history(prepare_project(root, "history", "nested"), broken)
    result = grade(root, "history", "nested")
    assert result["checks"]["base.failed_pages"]
    assert result["checks"]["base.browser"] is not broken, result
    assert result["passed"] is not broken, result


def test_original_data_is_not_overwritten_by_probe(tmp_path):
    root = prepare_project(tmp_path / "sample", "dates")
    _dates(root)
    with (root / "records.py").open("a") as handle:
        handle.write("\nROWS.clear()\n")
    result = grade(root, "dates")
    assert not result["checks"]["base.original"]
    assert result["checks"]["alternate.original"]
    assert not result["passed"]


def test_browser_unavailable_is_not_success(tmp_path, monkeypatch):
    def unavailable(*args):
        raise ImportError("playwright")

    monkeypatch.setattr("evals.grade_complex._browser", unavailable)
    root = prepare_project(tmp_path / "sample", "history")
    _history(root)
    result = grade(root, "history")
    assert result["checks"]["base.failed_pages"]
    assert not result["checks"]["base.browser"]
    assert result["errors"]["base"] == "ImportError"
    assert not result["passed"]
