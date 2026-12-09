"""`BioAnalyzer analyze`: API URL forms, exit codes, and clean stdout.

Regressions:
- README recommends a *root* BIOANALYZER_API_URL, but the CLI used the value
  verbatim as the /api/v1 base, so every request went to <root>/analyze/<pmid>
  (404). check_backend_health() also ignored the setting (hardcoded localhost).
- `analyze` exited 0 even when every PMID failed or the --file was unreadable.
- Progress lines went to stdout, so `--format csv > out.csv` wrote them into
  the CSV ahead of the header (R's read.csv then misparses it).
"""

import csv
import io
import sys
from unittest.mock import MagicMock

import pytest

from scripts.api_url import api_root, api_versioned_base
from scripts.cli import BioAnalyzerCLI, main


@pytest.mark.parametrize(
    "url,base,root",
    [
        ("http://h:8001", "http://h:8001/api/v1", "http://h:8001"),
        ("http://h:8001/", "http://h:8001/api/v1", "http://h:8001"),
        ("http://h:8001/api/v1", "http://h:8001/api/v1", "http://h:8001"),
        ("http://h:8001/api/v1/", "http://h:8001/api/v1", "http://h:8001"),
        ("http://h/api/v2", "http://h/api/v2", "http://h"),
        (None, "http://localhost:8000/api/v1", "http://localhost:8000"),
        ("", "http://localhost:8000/api/v1", "http://localhost:8000"),
    ],
)
def test_api_url_forms(url, base, root):
    assert api_versioned_base(url) == base
    assert api_root(url) == root


def test_root_url_reaches_v1_analyze_and_root_health(monkeypatch):
    monkeypatch.setenv("BIOANALYZER_API_URL", "http://remote-host:9000")
    seen = []

    def fake_get(url, params=None, timeout=None):
        seen.append(url)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"pmid": "123"}
        return resp

    cli = BioAnalyzerCLI()
    monkeypatch.setattr(cli._session, "get", fake_get)
    cli._fetch_analysis("123", refresh=False, request_timeout=5)
    cli.check_backend_health()
    assert seen == [
        "http://remote-host:9000/api/v1/analyze/123",
        "http://remote-host:9000/health",
    ]


def _fake_analysis(pmid):
    return {
        "pmid": pmid,
        "title": f"Title {pmid}",
        "journal": "J",
        "fields": {},
        "has_differential_abundance": False,
        "differential_abundance_confidence": 0.0,
        "in_bugsigdb": False,
    }


def _session_get(fail=()):
    def fake_get(url, params=None, timeout=None):
        pmid = url.rsplit("/", 1)[-1]
        resp = MagicMock()
        if pmid in fail:
            resp.status_code = 500
            resp.json.return_value = {"detail": "Internal server error"}
        else:
            resp.status_code = 200
            resp.json.return_value = _fake_analysis(pmid)
        return resp

    return fake_get


def _run_main(monkeypatch, argv, fail=()):
    monkeypatch.setattr(sys, "argv", ["BioAnalyzer", *argv])
    monkeypatch.setattr(
        "scripts.cli.requests.Session.get",
        lambda self, *a, **k: _session_get(fail)(*a, **k),
    )
    main()


def test_all_failed_exits_nonzero(monkeypatch):
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, ["analyze", "1", "2"], fail={"1", "2"})
    assert exc.value.code == 1


def test_unreadable_pmid_file_exits_nonzero(monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, ["analyze", "--file", str(tmp_path / "missing.txt")])
    assert exc.value.code == 1


def test_no_pmids_exits_nonzero(monkeypatch, tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("\n\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, ["analyze", "--file", str(empty)])
    assert exc.value.code == 1


def test_success_and_partial_failure_exit_zero(monkeypatch, capsys):
    _run_main(monkeypatch, ["analyze", "1", "2", "--format", "json"], fail={"2"})
    err = capsys.readouterr().err
    assert "1/2 PMID(s) failed: 2" in err


def test_csv_on_stdout_is_clean(monkeypatch, capsys):
    _run_main(monkeypatch, ["analyze", "11", "22", "--format", "csv"])
    out, err = capsys.readouterr()
    rows = list(csv.DictReader(io.StringIO(out)))
    assert [r["PMID"] for r in rows] == ["11", "22"]
    assert out.startswith("PMID,")
    assert "Analysing" in err and "Analysing" not in out


def test_importing_cli_does_not_import_the_app_package():
    """Host-side commands (start/stop/status) run without the app's deps;
    importing `app` would also load settings and create ./logs/."""
    import subprocess

    code = (
        "import sys; import scripts.cli; "
        "sys.exit(1 if any(m == 'app' or m.startswith('app.') for m in sys.modules) else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
