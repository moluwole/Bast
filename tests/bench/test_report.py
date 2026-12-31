"""bench/ladder/report.py: medians, ratios and "Bast ahead" marks, the marker block, and the CI gate."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from bench.ladder import common, report

RESULTS_TEMPLATE = "intro text\n\n<!-- ladder:start -->\nold table\n<!-- ladder:end -->\n\nclosing text, untouched\n"


def run(rps: float, p50: float, p99: float, status: dict[str, int] | None = None) -> dict[str, Any]:
    return {"rps": rps, "p50": p50, "p99": p99, "status": status or {"200": 100}}


def app(*runs: dict[str, Any]) -> dict[str, Any]:
    return {"runs": list(runs)}


def fixture() -> dict[str, Any]:
    """Rung 1 quote: Bast is ahead on both. Rung 2 list: Bast ahead on RPS only. Two runs each."""
    return {
        "meta": {
            "date": "2026-12-03",
            "commit": "abc1234",
            "runs": 2,
            "duration": 15,
            "connections": 64,
            "approve_pool": 1_200_000,
            "machine": "test machine",
            "versions": {"Python": "3.12", "Bast": "2.0.0.dev0"},
        },
        "results": {
            "1": {
                "POST /api/quote": {
                    "bast": app(run(1000, 10.0, 20.0), run(2000, 20.0, 40.0)),
                    "fastapi": app(run(1000, 20.0, 50.0), run(1000, 30.0, 70.0)),
                }
            },
            "2": {
                "GET /api/orders?first=25": {
                    "bast": app(run(900, 10.0, 90.0), run(1100, 14.0, 110.0)),
                    "fastapi": app(run(400, 10.0, 60.0), run(600, 14.0, 80.0)),
                }
            },
        },
        "stretch": {
            "GET /api/orders?first=25": {
                "bast": app(run(1000, 10.0, 20.0), run(2000, 20.0, 40.0)),
                "stretch": app(run(3000, 5.0, 10.0), run(3000, 7.0, 14.0)),
            }
        },
    }


def test_median_of_two_runs_is_their_mean() -> None:
    assert report.summarise([run(1000, 10, 20), run(2000, 20, 40)]) == {"rps": 1500, "p50": 15, "p99": 30}


def test_rows_have_medians_ratios_and_ahead_marks() -> None:
    block = report.render(fixture())
    lines = block.splitlines()
    quote = next(line for line in lines if "POST /api/quote" in line and line.startswith("| 1"))
    cells = [cell.strip() for cell in quote.strip("|").split("|")]
    # rung, endpoint, Bast rps, FastAPI rps, ratio, Bast p99, FastAPI p99, ratio, ahead rps, ahead p99
    assert cells[2:] == ["1,500", "1,000", "1.50", "30.0", "60.0", "0.50", "yes", "yes"]
    listing = next(line for line in lines if "GET /api/orders" in line and line.startswith("| 2"))
    cells = [cell.strip() for cell in listing.strip("|").split("|")]
    assert cells[2:] == ["1,000", "500", "2.00", "100.0", "70.0", "1.43", "yes", "no"]


def test_stretch_is_its_own_line_and_the_verdict_counts_misses() -> None:
    block = report.render(fixture())
    stretch = next(line for line in block.splitlines() if line.startswith("| 5 ("))
    cells = [cell.strip() for cell in stretch.strip("|").split("|")]
    assert cells[2:] == ["1,500", "3,000", "0.50", "30.0", "12.0", "2.50", "no", "no"]
    assert "1 of 2" in block  # rows where Bast is ahead on both RPS and p99
    assert "abc1234" in block and "test machine" in block and "1 200 000" in block


def test_update_replaces_only_the_marked_block(tmp_path: Path) -> None:
    path = tmp_path / "RESULTS.md"
    path.write_text(RESULTS_TEMPLATE)
    report.update(path, "NEW BLOCK")
    text = path.read_text()
    assert text == "intro text\n\n<!-- ladder:start -->\nNEW BLOCK\n<!-- ladder:end -->\n\nclosing text, untouched\n"


def test_update_appends_markers_when_missing(tmp_path: Path) -> None:
    path = tmp_path / "RESULTS.md"
    path.write_text("only prose\n")
    report.update(path, "NEW BLOCK")
    text = path.read_text()
    assert text.startswith("only prose\n") and "<!-- ladder:start -->\nNEW BLOCK\n<!-- ladder:end -->" in text


def test_cli_writes_the_block(tmp_path: Path) -> None:
    results, md = tmp_path / "results.json", tmp_path / "RESULTS.md"
    results.write_text(json.dumps(fixture()))
    md.write_text(RESULTS_TEMPLATE)
    assert report.main(["write", str(results), "--results", str(md)]) == 0
    text = md.read_text()
    assert text.startswith("intro text") and text.endswith("closing text, untouched\n")
    assert "old table" not in text and "1,500" in text


def test_gate_passes_when_the_ratio_to_fastapi_holds_within_tolerance() -> None:
    baseline, current = fixture(), fixture()
    for r in current["results"]["1"]["POST /api/quote"]["bast"]["runs"]:  # ratio 11% down: inside 12%
        r["rps"] *= 0.89
        r["p99"] *= 3  # p99 never fails the gate
    assert report.regressions(current, baseline) == []


def test_gate_ignores_a_slower_runner_that_slows_both_apps() -> None:
    baseline, current = fixture(), fixture()
    for apps in current["results"].values():
        for both in apps.values():
            for name in ("bast", "fastapi"):
                for r in both[name]["runs"]:  # a CPU half as fast: absolute numbers halve, ratios hold
                    r["rps"] *= 0.5
                    r["p99"] *= 2
    assert report.regressions(current, baseline) == []


def test_gate_flags_a_drop_in_the_ratio_to_fastapi() -> None:
    baseline, current = fixture(), copy.deepcopy(fixture())
    for r in current["results"]["1"]["POST /api/quote"]["bast"]["runs"]:
        r["rps"] *= 0.85
    for r in current["results"]["2"]["GET /api/orders?first=25"]["fastapi"]["runs"]:
        r["rps"] *= 1.2  # FastAPI faster on the same runner: Bast's ratio falls by 1/6
    found = report.regressions(current, baseline)
    assert len(found) == 2
    assert "rung 1" in found[0] and "requests/s" in found[0] and "ratio" in found[0]
    assert "rung 2" in found[1] and "-16.7%" in found[1]


def test_p99_ratio_rise_is_a_note_not_a_regression() -> None:
    baseline, current = fixture(), fixture()
    for r in current["results"]["2"]["GET /api/orders?first=25"]["bast"]["runs"]:
        r["p99"] *= 1.5
    assert report.regressions(current, baseline) == []
    notes = report.p99_notes(current, baseline)
    assert len(notes) == 1 and "rung 2" in notes[0] and "p99" in notes[0] and "+50.0%" in notes[0]


def test_gate_cli_exit_codes(tmp_path: Path) -> None:
    good, bad, base = tmp_path / "good.json", tmp_path / "bad.json", tmp_path / "base.json"
    base.write_text(json.dumps(fixture()))
    good.write_text(json.dumps(fixture()))
    bad.write_text(json.dumps(_slower(fixture())))
    assert report.main(["check", str(good), str(base)]) == 0
    assert report.main(["check", str(bad), str(base)]) == 3  # only slower rows: one more measurement may clear them


def test_gate_fails_on_rungs_missing_from_either_side() -> None:
    baseline, current = fixture(), fixture()
    del current["results"]["2"]  # a run with --rungs 1
    current["results"]["1"]["GET /renamed"] = current["results"]["1"].pop("POST /api/quote")
    found = report.regressions(current, baseline)
    assert any("rung 1 POST /api/quote" in m and "missing from this run" in m for m in found)
    assert any("rung 2 GET /api/orders?first=25" in m and "missing from this run" in m for m in found)
    assert any("rung 1 GET /renamed" in m and "missing from the baseline" in m for m in found)


def test_gate_fails_when_nothing_was_compared() -> None:
    baseline = fixture()
    current = {**fixture(), "results": {}}
    assert any("nothing to compare" in m for m in report.regressions(current, baseline))


def test_gate_flags_a_rise_in_non_2xx_responses() -> None:
    baseline, current = fixture(), fixture()
    for r in current["results"]["1"]["POST /api/quote"]["bast"]["runs"]:
        r["rps"] *= 1.5  # faster, because it now answers errors
        r["status"] = {"200": 50, "500": 50}
    found = report.regressions(current, baseline)
    assert len(found) == 1 and "rung 1" in found[0] and "not 2xx" in found[0]


def test_gate_tolerates_a_small_non_2xx_share_already_in_the_baseline() -> None:
    baseline, current = fixture(), fixture()
    for data, bad in ((baseline, 5), (current, 6)):  # 5% then 6%: +1 point, at the margin
        for r in data["results"]["1"]["POST /api/quote"]["bast"]["runs"]:
            r["status"] = {"200": 95 + (5 - bad), "403": bad}
    assert report.regressions(current, baseline) == []


def _provisional(data: dict[str, Any]) -> dict[str, Any]:
    data["meta"]["provisional"] = True
    return data


def _slower(data: dict[str, Any]) -> dict[str, Any]:
    for r in data["results"]["1"]["POST /api/quote"]["bast"]["runs"]:
        r["rps"] = 750  # half the median, every run alike: slower, and not noisy
        r["p99"] *= 3
    return data


def _check(tmp_path: Path, current: dict[str, Any], baseline: dict[str, Any]) -> int:
    now, base = tmp_path / "now.json", tmp_path / "base.json"
    now.write_text(json.dumps(current))
    base.write_text(json.dumps(baseline))
    return report.main(["check", str(now), str(base)])


def test_provisional_baseline_warns_on_slower_numbers_and_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _check(tmp_path, _slower(fixture()), _provisional(fixture())) == 0
    lines = capsys.readouterr().out.splitlines()
    warnings = [line for line in lines if line.startswith("WARNING ")]
    assert len(warnings) == 1 and "rung 1 POST /api/quote" in warnings[0]
    assert any(line.startswith("NOTE rung 1 POST /api/quote: p99") for line in lines)
    assert not any(line.startswith("REGRESSION") for line in lines)
    assert "provisional" in lines[-2] and lines[-1] == "no regression against the baseline"


def test_firm_baseline_still_fails_on_slower_numbers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = fixture()
    assert report.is_provisional(baseline) is False
    assert _check(tmp_path, _slower(fixture()), baseline) == 3
    lines = capsys.readouterr().out.splitlines()
    assert len([line for line in lines if line.startswith("REGRESSION ")]) == 1
    assert len([line for line in lines if line.startswith("NOTE ")]) == 1
    assert not any(line.startswith("WARNING") for line in lines)


def test_provisional_flag_must_be_true_to_count() -> None:
    baseline = fixture()
    baseline["meta"]["provisional"] = "yes"
    assert report.is_provisional(baseline) is False


def test_provisional_baseline_still_fails_on_mismatched_rungs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    current = fixture()
    del current["results"]["2"]
    assert _check(tmp_path, current, _provisional(fixture())) == 1
    assert "REGRESSION rung 2 GET /api/orders?first=25: in the baseline but missing" in capsys.readouterr().out


def test_provisional_baseline_still_fails_when_nothing_was_compared(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _check(tmp_path, {**fixture(), "results": {}}, _provisional(fixture())) == 1
    assert "REGRESSION nothing to compare" in capsys.readouterr().out


def test_provisional_baseline_still_fails_on_a_rise_in_non_2xx(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    current = fixture()
    for r in current["results"]["1"]["POST /api/quote"]["bast"]["runs"]:
        r["status"] = {"200": 50, "500": 50}
    assert _check(tmp_path, current, _provisional(fixture())) == 1
    assert "not 2xx" in capsys.readouterr().out


def job_runs(*rates: float) -> dict[str, Any]:
    return {"runs": [{"jobs_per_s": rate, "jobs": 10_000, "seconds": 10_000 / rate if rate else 0.0} for rate in rates]}


def with_jobs(data: dict[str, Any]) -> dict[str, Any]:
    """The fixture plus a rung 6 `jobs` block: two worker concurrencies, two runs each."""
    data["jobs"] = {
        "concurrency 1": {"bast": job_runs(100, 200), "fastapi": job_runs(50, 100)},
        "concurrency 4": {"bast": job_runs(300, 500), "fastapi": job_runs(800, 1000)},
    }
    return data


def test_render_jobs_table() -> None:
    lines = report.render(with_jobs(fixture())).splitlines()
    header = next(line for line in lines if "jobs/s" in line and line.startswith("| workers"))
    assert header == "| workers | Bast jobs/s | FastAPI + Celery jobs/s | ratio | Bast ahead |"
    one = next(line for line in lines if line.startswith("| 1 |"))
    four = next(line for line in lines if line.startswith("| 4 |"))
    assert [c.strip() for c in one.strip("|").split("|")] == ["1", "150", "75", "2.00", "yes"]
    assert [c.strip() for c in four.strip("|").split("|")] == ["4", "400", "900", "0.44", "no"]
    text = "\n".join(lines)
    assert "panther worker --concurrency N" in text
    assert "celery -A bench.ladder.celery_app:celery worker" in text
    assert "--pool solo" in text and "--pool threads --concurrency 4" in text


def test_render_jobs_names_the_exact_worker_commands_from_meta() -> None:
    data = with_jobs(fixture())
    data["meta"]["worker_commands"] = {
        "concurrency 1": {"bast": "panther worker --concurrency 1", "fastapi": "celery -A x worker --without-gossip --pool solo"},
        "concurrency 4": {"bast": "panther worker --concurrency 4", "fastapi": "celery -A x worker --pool threads --concurrency 4"},
    }
    text = report.render(data)
    assert "`celery -A x worker --without-gossip --pool solo`" in text
    assert "`panther worker --concurrency 4`" in text
    assert "`celery -A x worker --pool threads --concurrency 4`" in text


def test_render_jobs_table_survives_a_zero_rival() -> None:
    data = with_jobs(fixture())
    data["jobs"]["concurrency 1"]["fastapi"] = job_runs(0.0)
    row = next(line for line in report.render(data).splitlines() if line.startswith("| 1 |"))
    assert [c.strip() for c in row.strip("|").split("|")] == ["1", "150", "0", "n/a", "no"]


def _run_on_line(data: dict[str, Any]) -> str:
    return next(line for line in report.render(data).splitlines() if line.startswith("Run on "))


def test_run_on_line_names_rungs_jobs_and_stretch_from_meta() -> None:
    data = with_jobs(fixture())
    data["meta"].update({"rungs": [6], "jobs": 5000, "stretch": True})
    line = _run_on_line(data)
    assert "--runs 2 --duration 15 --connections 64 --rungs 6 --jobs 5000 --stretch`" in line


def test_run_on_line_omits_absent_keys_all_rungs_and_no_stretch() -> None:
    plain = _run_on_line(fixture())
    assert "--runs 2 --duration 15 --connections 64`:" in plain
    data = fixture()
    data["meta"].update({"rungs": list(report.common.RUNGS), "stretch": False})
    assert _run_on_line(data) == plain


def test_run_on_line_writes_a_rung_range() -> None:
    data = fixture()
    data["meta"]["rungs"] = [2, 3, 4]
    assert "--rungs 2-4`" in _run_on_line(data)


def test_render_without_jobs_has_no_jobs_table() -> None:
    block = report.render(fixture())
    assert "jobs/s" not in block and "celery" not in block.lower()


def test_check_jobs_slower_is_regression(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = with_jobs(fixture()), with_jobs(fixture())
    current["jobs"]["concurrency 4"]["bast"] = job_runs(250, 250)  # ratio 250/900 against 400/900: -37.5%
    found = report.regressions(current, baseline)
    assert len(found) == 1 and "jobs concurrency 4" in found[0] and "jobs/s" in found[0] and "-37.5%" in found[0]
    assert _check(tmp_path, current, baseline) == 3
    assert "REGRESSION jobs concurrency 4" in capsys.readouterr().out
    # a provisional baseline only warns
    assert _check(tmp_path, current, _provisional(with_jobs(fixture()))) == 0
    assert "WARNING jobs concurrency 4" in capsys.readouterr().out


def test_check_jobs_ratio_within_tolerance() -> None:
    baseline, current = with_jobs(fixture()), with_jobs(fixture())
    current["jobs"]["concurrency 1"]["bast"] = job_runs(134, 134)  # ratio 134/75 against 150/75: -10.7%
    assert report.regressions(current, baseline) == []


def test_check_jobs_follows_celery_on_the_same_runner() -> None:
    baseline, current = with_jobs(fixture()), with_jobs(fixture())
    current["jobs"]["concurrency 1"]["bast"] = job_runs(75, 75)  # half as fast, and so is Celery: ratio holds
    current["jobs"]["concurrency 1"]["fastapi"] = job_runs(37.5, 37.5)
    assert report.regressions(current, baseline) == []
    current["jobs"]["concurrency 1"]["fastapi"] = job_runs(75, 75)  # Celery unchanged: ratio -50%
    found = report.regressions(current, baseline)
    assert len(found) == 1 and "jobs concurrency 1" in found[0]


def test_run_on_line_names_the_cpu_model() -> None:
    data = fixture()
    data["meta"]["machine"] = "AMD EPYC 7763 64-Core Processor, 4 CPUs and 15.6 GiB in the Docker VM; host Linux x86_64"
    assert "on AMD EPYC 7763 64-Core Processor (4 CPUs)" in _run_on_line(data)


def test_check_jobs_missing_from_baseline_is_broken(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    current = with_jobs(fixture())
    assert any("jobs concurrency 1" in m and "missing from the baseline" in m for m in report.regressions(current, fixture()))
    # broken even when the baseline is provisional
    assert _check(tmp_path, current, _provisional(fixture())) == 1
    assert "REGRESSION jobs concurrency 4: in this run but missing from the baseline" in capsys.readouterr().out


def test_check_jobs_missing_from_run_is_broken() -> None:
    baseline, current = with_jobs(fixture()), with_jobs(fixture())
    del current["jobs"]["concurrency 4"]
    found = report.regressions(current, baseline)
    assert len(found) == 1 and "jobs concurrency 4" in found[0] and "missing from this run" in found[0]


def test_write_to_named_marker(tmp_path: Path) -> None:
    results, md = tmp_path / "results.json", tmp_path / "RESULTS.md"
    results.write_text(json.dumps(with_jobs(fixture())))
    md.write_text(RESULTS_TEMPLATE + "\n<!-- rung6:start -->\nold rung 6\n<!-- rung6:end -->\n")
    assert report.main(["write", str(results), "--results", str(md), "--marker", "rung6"]) == 0
    text = md.read_text()
    assert "<!-- ladder:start -->\nold table\n<!-- ladder:end -->" in text
    assert "old rung 6" not in text and "FastAPI + Celery jobs/s" in text
    assert text.count("<!-- rung6:start -->") == 1


def with_cpu(data: dict[str, Any]) -> dict[str, Any]:
    """`with_jobs` plus each job run's worker CPU per job (ms)."""
    cpu = {
        ("concurrency 1", "bast"): (1.5, 2.5),
        ("concurrency 1", "fastapi"): (1.0, 1.2),
        ("concurrency 4", "bast"): (1.4, 1.6, 9.0),
        ("concurrency 4", "fastapi"): (2.0, 2.2),
    }
    for (label, name), values in cpu.items():
        runs = data["jobs"][label][name]["runs"]
        while len(runs) < len(values):
            runs.append(dict(runs[-1]))
        for r, value in zip(runs, values, strict=True):
            r["cpu_ms_per_job"] = value
    return data


def test_render_jobs_table_adds_the_median_worker_cpu_per_job() -> None:
    lines = report.render(with_cpu(with_jobs(fixture()))).splitlines()
    header = next(line for line in lines if line.startswith("| workers"))
    assert header == (
        "| workers | Bast jobs/s | FastAPI + Celery jobs/s | ratio | Bast ahead | Bast CPU ms/job | Celery CPU ms/job |"
    )
    assert next(line for line in lines if line.startswith("|---:")).count("|") == 8
    one = next(line for line in lines if line.startswith("| 1 |"))
    four = next(line for line in lines if line.startswith("| 4 |"))
    assert [c.strip() for c in one.strip("|").split("|")][5:] == ["2.00", "1.10"]
    assert [c.strip() for c in four.strip("|").split("|")][5:] == ["1.60", "2.10"]  # median of 1.4, 1.6, 9.0


def test_render_jobs_table_has_no_cpu_columns_unless_every_run_carries_it() -> None:
    data = with_cpu(with_jobs(fixture()))
    del data["jobs"]["concurrency 4"]["fastapi"]["runs"][0]["cpu_ms_per_job"]
    assert "CPU ms/job" not in report.render(data)


def test_check_treats_a_partial_run_as_broken(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    current = with_jobs(fixture())
    current["meta"]["partial"] = True
    current["jobs"]["concurrency 4"]["bast"]["runs"] = []  # a run that failed before finishing
    assert _check(tmp_path, current, _provisional(with_jobs(fixture()))) == 1
    assert "REGRESSION this run is partial" in capsys.readouterr().out


def test_check_treats_a_partial_baseline_as_broken() -> None:
    baseline = fixture()
    baseline["meta"]["partial"] = True
    assert any("baseline is partial" in m for m in report.regressions(fixture(), baseline))


def test_rung_7_row_and_note() -> None:
    data = fixture()
    data["results"]["7"] = {
        "GET /orders": {
            "bast": app(run(800, 10.0, 30.0), run(800, 10.0, 30.0)),
            "fastapi": app(run(1000, 10.0, 20.0), run(1000, 10.0, 20.0)),
        }
    }
    text = report.render(data)
    row = next(line for line in text.splitlines() if line.startswith("| 7 "))
    assert row.startswith("| 7 (database+auth+organizations+audit+views) | GET /orders | 800 | 1,000 | 0.80 |")
    assert report.PAGE_NOTE in text
    assert report.PAGE_NOTE not in report.render(fixture())


@pytest.fixture
def rung_7_is_new(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(report, "UNBASELINED", frozenset({"7"}))


@pytest.mark.usefixtures("rung_7_is_new")
def test_a_rung_new_since_the_baseline_is_noted_not_gated(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = fixture(), fixture()
    current["results"]["7"] = {"GET /orders": current["results"]["2"]["GET /api/orders?first=25"]}
    assert not any("rung 7" in m for m in report.regressions(current, baseline))
    assert report.new_rungs(current, baseline) == [
        "rung 7: new since the baseline, so not gated (re-baseline from this workflow's bench-results artifact to gate it)"
    ]
    assert _check(tmp_path, current, baseline) == 0
    assert "NOTE rung 7: new since the baseline" in capsys.readouterr().out


def _with_versions(data: dict[str, Any], **versions: str) -> dict[str, Any]:
    data = copy.deepcopy(data)
    data["meta"]["versions"] = versions
    return data


def test_other_library_versions_than_the_baseline_s_are_noted_not_gated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = _with_versions(fixture(), fastapi="0.165.1", granian="2.8.9", celery="5.7.0")
    current = _with_versions(fixture(), fastapi="0.170.6", granian="2.8.9", asyncpg="0.32.0")
    assert _check(tmp_path, current, baseline) == 0
    assert (
        "NOTE other versions than the baseline's, so a changed ratio may not be Bast's: "
        "asyncpg none -> 0.32.0, celery 5.7.0 -> none, fastapi 0.165.1 -> 0.170.6\n"
    ) in capsys.readouterr().out


def test_the_baseline_s_own_versions_are_not_noted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Bast's own version is what is measured, and Docker is the runner's.
    baseline = _with_versions(fixture(), fastapi="0.165.1", Bast="2.0.0a1", Docker="29.4.2")
    current = _with_versions(fixture(), fastapi="0.165.1", Bast="2.0.0a2", Docker="30.0.0")
    assert _check(tmp_path, current, baseline) == 0
    assert "other versions" not in capsys.readouterr().out


def test_a_run_or_baseline_without_versions_is_not_noted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bare = fixture()
    bare["meta"].pop("versions", None)
    assert _check(tmp_path, _with_versions(fixture(), fastapi="0.165.1"), bare) == 0
    assert _check(tmp_path, bare, _with_versions(fixture(), fastapi="0.165.1")) == 0
    assert "other versions" not in capsys.readouterr().out


def test_a_lower_rung_missing_from_the_baseline_still_fails() -> None:
    baseline, current = fixture(), fixture()
    del baseline["results"]["1"]  # a re-baseline that left a lower rung out: not a new rung
    assert any("rung 1" in m and "missing from the baseline" in m for m in report.regressions(current, baseline))
    assert report.new_rungs(current, baseline) == []


@pytest.mark.usefixtures("rung_7_is_new")
def test_a_new_rung_answering_errors_fails() -> None:
    baseline, current = fixture(), fixture()
    current["results"]["7"] = {"GET /orders": current["results"]["2"]["GET /api/orders?first=25"]}
    current["results"]["7"]["GET /orders"]["bast"]["runs"][0]["status"] = {"200": 10, "303": 90}
    broken = report.regressions(current, baseline)
    assert any("rung 7 GET /orders" in m and "bast" in m and "not 2xx" in m for m in broken)


def test_a_top_rung_a_re_baseline_left_out_still_fails() -> None:
    baseline, current = fixture(), fixture()
    del baseline["results"]["2"]  # the highest rung, left out: not in UNBASELINED, so not "new"
    assert any("rung 2" in m and "missing from the baseline" in m for m in report.regressions(current, baseline))
    assert report.new_rungs(current, baseline) == []


# --- merge: bench.yml runs the ladder as shards on separate runners and joins their JSON into one file


def _shard(
    whole: dict[str, Any], machine: str, rungs: tuple[str, ...] = (), jobs: tuple[str, ...] = (), stretch: bool = False
) -> dict[str, Any]:
    """The part of `whole` one shard measures: some rungs, some job concurrencies, maybe the stretch app."""
    meta = copy.deepcopy(whole["meta"]) | {"machine": machine, "rungs": [int(r) for r in rungs]}
    meta["job_concurrency"] = [int(label.split()[1]) for label in jobs]
    data: dict[str, Any] = {"meta": meta, "results": {r: copy.deepcopy(whole["results"][r]) for r in rungs}}
    if jobs:
        data["jobs"] = {label: copy.deepcopy(whole["jobs"][label]) for label in jobs}
        meta["worker_commands"] = {label: {"bast": f"panther {label}", "fastapi": f"celery {label}"} for label in jobs}
    if stretch:
        data["stretch"] = copy.deepcopy(whole["stretch"])
    return data


def _shards() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    whole = with_jobs(fixture())
    return whole, [
        _shard(whole, "machine A", rungs=("1",), stretch=True),
        _shard(whole, "machine B", rungs=("2",)),
        _shard(whole, "machine A", jobs=("concurrency 1",)),
        _shard(whole, "machine C", jobs=("concurrency 4",)),
    ]


def test_merge_joins_every_shard_into_one_run() -> None:
    whole, shards = _shards()
    merged = report.merge(shards)
    assert merged["results"] == whole["results"]
    assert merged["jobs"] == whole["jobs"]
    assert merged["stretch"] == whole["stretch"]
    assert merged["meta"]["rungs"] == [1, 2]
    assert merged["meta"]["job_concurrency"] == [1, 4]
    assert list(merged["meta"]["worker_commands"]) == ["concurrency 1", "concurrency 4"]
    assert "partial" not in merged["meta"]


def test_merged_run_gates_like_the_whole_run() -> None:
    whole, shards = _shards()
    assert report.compare(report.merge(shards), whole) == ([], [])


def test_merge_records_each_shard_and_every_machine() -> None:
    _, shards = _shards()
    meta = report.merge(shards)["meta"]
    assert [s["machine"] for s in meta["shards"]] == ["machine A", "machine B", "machine A", "machine C"]
    assert [s["rungs"] for s in meta["shards"]] == [[1], [2], [], []]
    assert meta["machine"] == "machine A; machine B; machine C"


def test_merge_keeps_one_machine_as_is() -> None:
    whole, _ = _shards()
    shards = [_shard(whole, "machine A", rungs=("1",)), _shard(whole, "machine A", rungs=("2",))]
    assert report.merge(shards)["meta"]["machine"] == "machine A"


def test_merged_run_renders() -> None:
    _, shards = _shards()
    block = report.render(report.merge(shards))
    assert "| workers |" in block and "machine B" in block


@pytest.mark.parametrize("key", ["results", "jobs", "stretch"])
def test_merge_refuses_a_key_measured_twice(key: str) -> None:
    whole, shards = _shards()
    twice = {"results": _shard(whole, "machine D", rungs=("2",)), "jobs": _shard(whole, "machine D", jobs=("concurrency 4",)),
             "stretch": _shard(whole, "machine D", stretch=True)}[key]
    with pytest.raises(report.MergeError, match="more than one shard"):
        report.merge([*shards, twice])


@pytest.mark.parametrize("setting", ["commit", "runs", "duration", "connections", "approve_pool", "jobs"])
def test_merge_refuses_shards_run_with_different_settings(setting: str) -> None:
    _, shards = _shards()
    shards[1]["meta"][setting] = "something else"
    with pytest.raises(report.MergeError, match=setting):
        report.merge(shards)


def test_merge_refuses_nothing() -> None:
    with pytest.raises(report.MergeError):
        report.merge([])


def test_merge_of_a_partial_shard_is_partial() -> None:
    _, shards = _shards()
    shards[1]["meta"] = {"date": "2026-12-06", "rungs": [2], "partial": True, "error": "RuntimeError('boom')"}
    merged = report.merge(shards)
    assert merged["meta"]["partial"] is True
    assert "boom" in merged["meta"]["error"]
    assert report.compare(merged, _shards()[0])[0] == ["this run is partial (the run failed before finishing)"]


def test_a_missing_shard_fails_the_gate() -> None:
    whole, shards = _shards()
    broken, _ = report.compare(report.merge([s for s in shards if s["meta"]["machine"] != "machine C"]), whole)
    assert broken == ["jobs concurrency 4: in the baseline but missing from this run"]


def _write_all(tmp_path: Path, shards: list[dict[str, Any]]) -> list[str]:
    paths: list[str] = []
    for number, shard in enumerate(shards):
        path = tmp_path / f"shard-{number}" / "bench-results.json"
        path.parent.mkdir()
        path.write_text(json.dumps(shard))
        paths.append(str(path))
    return paths


def test_cli_merge_writes_the_joined_file(tmp_path: Path) -> None:
    whole, shards = _shards()
    out = tmp_path / "bench-results.json"
    assert report.main(["merge", str(out), *_write_all(tmp_path, shards)]) == 0
    assert report.compare(json.loads(out.read_text()), whole) == ([], [])
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps(whole))
    assert report.main(["check", str(out), str(baseline)]) == 0


def test_cli_merge_of_a_partial_shard_writes_the_partial_file_and_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, shards = _shards()
    shards[0]["meta"] |= {"partial": True, "error": "RuntimeError('boom')"}
    out = tmp_path / "bench-results.json"
    assert report.main(["merge", str(out), *_write_all(tmp_path, shards)]) == 1
    assert not out.exists()
    assert json.loads((tmp_path / "bench-results.partial.json").read_text())["meta"]["partial"] is True
    assert "partial" in capsys.readouterr().out


def test_cli_merge_refuses_overlap_and_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, shards = _shards()
    out = tmp_path / "bench-results.json"
    assert report.main(["merge", str(out), *_write_all(tmp_path, [*shards, shards[1]])]) == 2
    assert not out.exists() and not (tmp_path / "bench-results.partial.json").exists()
    assert "more than one shard" in capsys.readouterr().out


def test_cli_merge_refuses_a_missing_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert report.main(["merge", str(tmp_path / "out.json"), str(tmp_path / "nope.json")]) == 2
    assert "nope.json" in capsys.readouterr().out


EPYC_7763 = "AMD EPYC 7763 64-Core Processor, 4 CPUs and 15.6 GiB in the Docker VM; host Linux x86_64"
EPYC_9V74 = "AMD EPYC 9V74 80-Core Processor, 4 CPUs and 15.6 GiB in the Docker VM; host Linux x86_64"


def test_run_on_line_of_a_merged_run_names_each_runner() -> None:
    whole = fixture()
    merged = report.merge([_shard(whole, EPYC_7763, rungs=("1",)), _shard(whole, EPYC_9V74, rungs=("2",))])
    line = _run_on_line(merged)
    assert "on 2 runners (AMD EPYC 7763 64-Core Processor (4 CPUs); AMD EPYC 9V74 80-Core Processor (4 CPUs))" in line


def test_run_on_line_of_a_merged_run_on_one_cpu_model_names_it_once() -> None:
    whole = fixture()
    merged = report.merge([_shard(whole, EPYC_7763, rungs=("1",)), _shard(whole, EPYC_7763, rungs=("2",))])
    assert "on AMD EPYC 7763 64-Core Processor (4 CPUs) at commit" in _run_on_line(merged)


def test_cli_merge_refuses_a_shard_with_no_meta(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, shards = _shards()
    out = tmp_path / "bench-results.json"
    assert report.main(["merge", str(out), *_write_all(tmp_path, [*shards, {"results": {}}])]) == 2
    assert not out.exists() and "no meta" in capsys.readouterr().out


def test_merge_refuses_a_partial_shard_from_another_commit() -> None:
    _, shards = _shards()
    shards[1]["meta"] |= {"commit": "0000000", "partial": True, "error": "RuntimeError('boom')"}
    with pytest.raises(report.MergeError, match="commit"):
        report.merge(shards)


def test_merge_names_the_shard_of_each_error() -> None:
    _, shards = _shards()
    shards[1]["meta"] |= {"partial": True, "error": "RuntimeError('one')"}
    shards[3]["meta"] |= {"partial": True, "error": "RuntimeError('two')"}
    assert report.merge(shards)["meta"]["error"] == "shard 2: RuntimeError('one'); shard 4: RuntimeError('two')"


def test_cli_merge_of_a_partial_shard_removes_a_stale_joined_file(tmp_path: Path) -> None:
    _, shards = _shards()
    shards[0]["meta"] |= {"partial": True, "error": "RuntimeError('boom')"}
    out = tmp_path / "bench-results.json"
    out.write_text("{}")  # an earlier merge's
    assert report.main(["merge", str(out), *_write_all(tmp_path, shards)]) == 1
    assert not out.exists()


def test_cli_merge_prints_a_shard_error_on_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, shards = _shards()
    shards[0]["meta"] |= {"partial": True, "error": "x\n::warning::injected"}  # no workflow command in the CI log
    assert report.main(["merge", str(tmp_path / "out.json"), *_write_all(tmp_path, shards)]) == 1
    assert not any(line.startswith("::") for line in capsys.readouterr().out.splitlines())


# --- noisy runners: a slower row whose runs spread widely is NOISY (a printed label; it still fails)


def tight() -> dict[str, Any]:
    """The fixture with every app's runs within 1% of each other (no noise)."""
    data = with_jobs(fixture())
    for entries in data["results"].values():
        for apps in entries.values():
            for app_ in apps.values():
                first = app_["runs"][0]
                app_["runs"] = [dict(first), dict(first, rps=first["rps"] * 1.01)]
    for apps in data["jobs"].values():
        for app_ in apps.values():
            rate = app_["runs"][0]["jobs_per_s"]
            app_["runs"] = [dict(app_["runs"][0]), dict(app_["runs"][0], jobs_per_s=rate * 1.01)]
    return data


def test_spread_is_the_range_over_the_median() -> None:
    assert report.spread([80.0, 100.0, 120.0]) == pytest.approx(0.4)
    assert report.spread([100.0]) == 0.0


def test_a_slower_row_with_tight_runs_is_not_noisy() -> None:
    baseline, current = tight(), tight()
    for r in current["results"]["1"]["POST /api/quote"]["bast"]["runs"]:
        r["rps"] *= 0.5
    _, slower = report.compare(current, baseline)
    assert len(slower) == 1 and report.noisy_slower(current, baseline) == []


def test_a_slower_row_whose_runs_spread_beyond_30_percent_is_noisy() -> None:
    baseline, current = tight(), tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    noisy = report.noisy_slower(current, baseline)
    assert len(noisy) == 1 and "rung 1 POST /api/quote" in noisy[0] and "spread 60%" in noisy[0]


def test_a_slower_job_row_whose_runs_spread_is_noisy() -> None:
    baseline, current = tight(), tight()
    current["jobs"]["concurrency 4"]["bast"] = job_runs(100, 200, 150)
    noisy = report.noisy_slower(current, baseline)
    assert len(noisy) == 1 and "jobs concurrency 4" in noisy[0]


def test_check_exits_3_when_every_failure_is_noisy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = tight(), tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    assert _check(tmp_path, current, baseline) == 3
    out = capsys.readouterr().out
    assert "NOISY rung 1 POST /api/quote" in out and "REGRESSION" not in out


def test_check_exits_3_when_every_failure_is_a_slower_row_noisy_or_not(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    for r in current["results"]["2"]["GET /api/orders?first=25"]["bast"]["runs"]:
        r["rps"] *= 0.5
    assert _check(tmp_path, current, baseline) == 3


def test_check_exits_1_on_a_broken_run_even_with_noisy_rows(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    del current["results"]["2"]
    assert _check(tmp_path, current, baseline) == 1


def test_check_names_the_runner(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    current = tight()
    current["meta"]["machine"] = EPYC_9V74
    _check(tmp_path, current, tight())
    assert "AMD EPYC 9V74 80-Core Processor (4 CPUs)" in capsys.readouterr().out


def test_shard_check_ignores_what_other_shards_measure(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    del current["results"]["2"], current["jobs"]["concurrency 4"]
    now, base = tmp_path / "now.json", tmp_path / "base.json"
    now.write_text(json.dumps(current))
    base.write_text(json.dumps(baseline))
    assert report.main(["check", "--shard", str(now), str(base)]) == 0
    assert report.main(["check", str(now), str(base)]) == 1


def test_shard_check_of_a_jobs_only_shard_compares_its_jobs(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    current["results"] = {}
    del current["jobs"]["concurrency 4"]
    current["jobs"]["concurrency 1"]["bast"] = job_runs(10, 10)
    now, base = tmp_path / "now.json", tmp_path / "base.json"
    now.write_text(json.dumps(current))
    base.write_text(json.dumps(baseline))
    assert report.main(["check", "--shard", str(now), str(base)]) == 3


def test_shard_check_of_an_unchanged_jobs_only_shard_passes(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    current["results"] = {}
    del current["jobs"]["concurrency 4"]
    now, base = tmp_path / "now.json", tmp_path / "base.json"
    now.write_text(json.dumps(current))
    base.write_text(json.dumps(baseline))
    assert report.main(["check", "--shard", str(now), str(base)]) == 0


def test_shard_check_exits_3_and_says_a_fresh_runner_measures_again(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = tight(), tight()
    del current["results"]["2"]
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    now, base = tmp_path / "now.json", tmp_path / "base.json"
    now.write_text(json.dumps(current))
    base.write_text(json.dumps(baseline))
    assert report.main(["check", "--shard", str(now), str(base)]) == 3
    assert "measure the shard once more on a fresh runner" in capsys.readouterr().out
    assert report.main(["check", str(now), str(base)]) == 1  # the whole run: rung 2 is missing


def test_whole_run_check_of_slower_rows_does_not_promise_a_retry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = tight(), tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    assert _check(tmp_path, current, baseline) == 3
    out = capsys.readouterr().out
    assert "fresh runner" not in out and "re-run the failing shard" in out


def test_provisional_baseline_only_warns_on_a_noisy_row(tmp_path: Path) -> None:
    baseline, current = _provisional(tight()), tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    assert _check(tmp_path, current, baseline) == 0


def test_check_prints_every_message_on_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = tight(), tight()
    current["meta"]["machine"] = "X\n::warning::m"  # no workflow command in the CI log
    entries = current["results"]["1"]
    entries["GET /x\r\n::error::e"] = entries.pop("POST /api/quote")
    _check(tmp_path, current, baseline)
    assert not any(line.startswith("::") for line in capsys.readouterr().out.splitlines())


@pytest.mark.usefixtures("rung_7_is_new")
def test_shard_check_of_a_shard_with_only_a_new_rung_passes(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    current["results"] = {"7": {"GET /orders": current["results"]["2"]["GET /api/orders?first=25"]}}
    del current["jobs"]
    now, base = tmp_path / "now.json", tmp_path / "base.json"
    now.write_text(json.dumps(current))
    base.write_text(json.dumps(baseline))
    assert report.main(["check", "--shard", str(now), str(base)]) == 0
    assert report.main(["check", str(now), str(base)]) == 1  # the whole run: every baselined rung is missing


# --- a second attempt on a fresh runner (`check --retry`): a row fails only when it is too slow in both


def _halve(data: dict[str, Any], rung: str, endpoint: str) -> dict[str, Any]:
    for r in data["results"][rung][endpoint]["bast"]["runs"]:
        r["rps"] *= 0.5  # steady runs: slower, not noisy
    return data


QUOTE, LIST = ("1", "POST /api/quote"), ("2", "GET /api/orders?first=25")


def _check_retry(tmp_path: Path, current: dict[str, Any], retry: dict[str, Any], baseline: dict[str, Any]) -> int:
    now, again, base = tmp_path / "now.json", tmp_path / "again.json", tmp_path / "base.json"
    now.write_text(json.dumps(current))
    again.write_text(json.dumps(retry))
    base.write_text(json.dumps(baseline))
    return report.main(["check", str(now), str(base), "--retry", str(again)])


def _retry_of(data: dict[str, Any], *keep: tuple[str, str]) -> dict[str, Any]:
    """`data` as a second attempt of only the shards measuring `keep` (no jobs)."""
    data = copy.deepcopy(data)
    data["results"] = {rung: {endpoint: data["results"][rung][endpoint]} for rung, endpoint in keep}
    del data["jobs"]
    return data


def test_a_row_too_slow_in_both_attempts_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = tight()
    current, retry = _halve(tight(), *QUOTE), _retry_of(_halve(tight(), *QUOTE), QUOTE)
    assert _check_retry(tmp_path, current, retry, baseline) == 1
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("REGRESSION rung 1 POST /api/quote"))
    assert "in both attempts" in line and line.count("0.5") >= 2  # both ratios are printed


def test_a_row_too_slow_only_in_the_first_attempt_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = tight()
    current, retry = _halve(tight(), *QUOTE), _retry_of(tight(), QUOTE)
    assert _check_retry(tmp_path, current, retry, baseline) == 0
    out = capsys.readouterr().out
    assert "CLEARED rung 1 POST /api/quote" in out and "REGRESSION" not in out


def test_a_different_row_too_slow_only_in_the_second_attempt_does_not_fail(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = tight()
    current = _halve(tight(), *QUOTE)
    retry = _retry_of(_halve(tight(), *LIST), QUOTE, LIST)  # the list was fine the first time
    assert _check_retry(tmp_path, current, retry, baseline) == 0
    assert "REGRESSION" not in capsys.readouterr().out


def test_a_slower_row_its_retry_did_not_measure_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = tight()
    current, retry = _halve(tight(), *QUOTE), _retry_of(tight(), LIST)
    assert _check_retry(tmp_path, current, retry, baseline) == 1
    assert "not measured again" in capsys.readouterr().out


def test_a_slower_job_row_too_slow_in_both_attempts_fails(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    current["jobs"]["concurrency 4"]["bast"] = job_runs(100, 101)
    retry = copy.deepcopy(current)
    retry["results"] = {}
    del retry["jobs"]["concurrency 1"]
    assert _check_retry(tmp_path, current, retry, baseline) == 1
    retry["jobs"]["concurrency 4"] = copy.deepcopy(tight()["jobs"]["concurrency 4"])
    assert _check_retry(tmp_path, current, retry, baseline) == 0


def test_a_broken_first_attempt_fails_whatever_the_retry(tmp_path: Path) -> None:
    baseline, current = tight(), tight()
    del current["results"]["2"]
    assert _check_retry(tmp_path, current, _retry_of(tight(), QUOTE, LIST), baseline) == 1


def test_a_partial_retry_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = tight()
    current, retry = _halve(tight(), *QUOTE), _retry_of(tight(), QUOTE)
    retry["meta"] |= {"partial": True, "error": "boom"}
    assert _check_retry(tmp_path, current, retry, baseline) == 1
    assert "second attempt is partial" in capsys.readouterr().out


def test_a_retry_answering_errors_fails(tmp_path: Path) -> None:
    baseline = tight()
    current, retry = _halve(tight(), *QUOTE), _retry_of(tight(), QUOTE)
    for r in retry["results"]["1"]["POST /api/quote"]["bast"]["runs"]:
        r["status"] = {"200": 50, "500": 50}
    assert _check_retry(tmp_path, current, retry, baseline) == 1


def test_check_with_a_retry_never_exits_3(tmp_path: Path) -> None:
    baseline = tight()
    current = tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    retry = _retry_of(current, QUOTE)
    assert _check_retry(tmp_path, current, retry, baseline) == 1


def test_a_clean_first_attempt_with_an_empty_retry_passes(tmp_path: Path) -> None:
    baseline = tight()
    assert _check_retry(tmp_path, tight(), _retry_of(tight()), baseline) == 0


def test_a_retry_with_zero_jobs_fails_cleanly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = tight(), tight()
    current["jobs"]["concurrency 4"]["bast"] = job_runs(100, 101)
    retry = copy.deepcopy(current)
    retry["results"] = {}
    del retry["jobs"]["concurrency 1"]
    retry["jobs"]["concurrency 4"]["bast"] = job_runs(0, 0)
    assert _check_retry(tmp_path, current, retry, baseline) == 1
    assert "the second attempt: jobs concurrency 4: a median of 0 jobs/s" in capsys.readouterr().out


def test_retry_does_not_take_shard(tmp_path: Path) -> None:
    now = tmp_path / "now.json"
    now.write_text(json.dumps(tight()))
    with pytest.raises(SystemExit) as exit_:
        report.main(["check", "--shard", str(now), str(now), "--retry", str(now)])
    assert exit_.value.code == 2


def test_a_noisy_row_too_slow_in_both_attempts_is_labelled_noisy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline, current = tight(), tight()
    current["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    assert _check_retry(tmp_path, current, _retry_of(_halve(tight(), *QUOTE), QUOTE), baseline) == 1
    out = capsys.readouterr().out
    assert "NOISY rung 1 POST /api/quote" in out and "too slow in both attempts" in out


def test_a_provisional_baseline_only_warns_with_a_retry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _provisional(tight())
    current, retry = _halve(tight(), *QUOTE), _retry_of(_halve(tight(), *QUOTE), QUOTE)
    assert _check_retry(tmp_path, current, retry, baseline) == 0
    assert "WARNING rung 1 POST /api/quote" in capsys.readouterr().out


def test_a_slower_row_with_an_empty_retry_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = tight()
    assert _check_retry(tmp_path, _halve(tight(), *QUOTE), _retry_of(tight()), baseline) == 1
    assert "not measured again" in capsys.readouterr().out


@pytest.mark.usefixtures("rung_7_is_new")
def test_a_new_rung_in_the_retry_is_not_gated(tmp_path: Path) -> None:
    baseline = tight()
    current = _halve(tight(), *QUOTE)
    retry = _retry_of(tight(), QUOTE)
    retry["results"]["7"] = {"GET /orders": copy.deepcopy(tight()["results"]["2"]["GET /api/orders?first=25"])}
    assert _check_retry(tmp_path, current, retry, baseline) == 0


# --- a slow runner cannot fail rung 1 on its own (SLOW_RUNNER_ROWS): an attempt whose FastAPI ran below SLOW_RUNNER of the
# row's reference rate, and whose ratio fell no more than SLOW_RUNNER_DROP, is not evidence of a regression


def _referenced(data: dict[str, Any]) -> dict[str, Any]:
    """`data` as a baseline whose meta names each row's reference rate: the rival's median in `tight()`."""
    data["meta"]["reference_rates"] = {
        "rung 1 POST /api/quote": 1005.0,
        "rung 2 GET /api/orders?first=25": 402.0,
        "jobs concurrency 1": 50.25,
        "jobs concurrency 4": 804.0,
    }
    return data


def _on_a_slow_runner(
    data: dict[str, Any], rung: str, endpoint: str, bast: float = 0.87, speed: float = 0.5
) -> dict[str, Any]:
    """Both apps of a row at `speed` (a slow runner at 0.5), Bast a further `bast` of that (its ratio drops to `bast`)."""
    for name, factor in (("bast", speed * bast), ("fastapi", speed)):
        for r in data["results"][rung][endpoint][name]["runs"]:
            r["rps"] *= factor
    return data


def _slow_retry(**kwargs: float) -> dict[str, Any]:
    """A second attempt of the shard measuring rungs 1 and 2, rung 1 on a slow runner (the list at full speed)."""
    return _retry_of(_on_a_slow_runner(tight(), *QUOTE, **kwargs), QUOTE, LIST)


def test_rung_1_too_slow_on_two_slow_runners_does_not_fail(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _referenced(tight())
    assert _check_retry(tmp_path, _on_a_slow_runner(tight(), *QUOTE), _slow_retry(), baseline) == 0
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("SLOW-RUNNER rung 1 POST /api/quote"))
    assert "both attempts ran on slow runners" in line and "REGRESSION" not in out
    assert "no regression against the baseline (1 row too slow only on slow runners, not failed)" in out


def test_a_row_too_slow_on_a_slow_runner_and_a_normal_one_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _referenced(tight())
    normal = _on_a_slow_runner(tight(), *QUOTE, speed=1.0)  # the same drop, on a runner at full speed
    assert _check_retry(tmp_path, _on_a_slow_runner(tight(), *QUOTE), _retry_of(normal, QUOTE, LIST), baseline) == 1
    assert "REGRESSION rung 1 POST /api/quote" in capsys.readouterr().out
    assert _check_retry(tmp_path, normal, _slow_retry(), baseline) == 1


def test_a_runner_at_80_percent_of_the_reference_is_not_slow(tmp_path: Path) -> None:
    baseline = _referenced(tight())
    current = _on_a_slow_runner(tight(), *QUOTE, speed=0.8)
    assert _check_retry(tmp_path, current, _slow_retry(speed=0.8), baseline) == 1
    assert _check_retry(tmp_path, _on_a_slow_runner(tight(), *QUOTE, speed=0.74), _slow_retry(speed=0.74), baseline) == 0


@pytest.mark.parametrize("drops", [(0.84, 0.84), (0.87, 0.84), (0.84, 0.87)])
def test_a_drop_beyond_15_percent_in_either_attempt_fails_even_on_slow_runners(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], drops: tuple[float, float]
) -> None:
    baseline = _referenced(tight())
    current = _on_a_slow_runner(tight(), *QUOTE, bast=drops[0])
    assert _check_retry(tmp_path, current, _slow_retry(bast=drops[1]), baseline) == 1
    assert "REGRESSION rung 1 POST /api/quote" in capsys.readouterr().out


def test_only_rung_1_is_excused_on_slow_runners(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _referenced(tight())  # the list has a reference rate, but slow runners show no bias there
    current = _on_a_slow_runner(tight(), *LIST)
    assert _check_retry(tmp_path, current, _retry_of(_on_a_slow_runner(tight(), *LIST), QUOTE, LIST), baseline) == 1
    assert "REGRESSION rung 2 GET /api/orders?first=25" in capsys.readouterr().out


def test_stale_reference_rates_excuse_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _referenced(tight())
    # every row's rival at half its reference: a slower FastAPI release or harness, not two slow runners
    current = _on_a_slow_runner(_on_a_slow_runner(tight(), *QUOTE), *LIST, bast=1.0)
    retry = _retry_of(copy.deepcopy(current), QUOTE, LIST)
    assert _check_retry(tmp_path, current, retry, baseline) == 1
    out = capsys.readouterr().out
    assert "REGRESSION rung 1 POST /api/quote" in out
    assert "NOTE the reference rates look stale in this run" in out


@pytest.mark.parametrize("rates", [None, {}, {"rung 1 POST /api/quoet": 1005.0}])
def test_without_a_reference_rate_a_slow_runner_is_not_excused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rates: dict[str, float] | None
) -> None:
    baseline = tight()
    if rates is not None:
        baseline["meta"]["reference_rates"] = rates
    assert _check_retry(tmp_path, _on_a_slow_runner(tight(), *QUOTE), _slow_retry(), baseline) == 1
    out = capsys.readouterr().out
    assert "REGRESSION rung 1 POST /api/quote" in out
    assert "NOTE rung 1 POST /api/quote has no reference rate in the baseline's meta.reference_rates" in out


def test_a_too_slow_message_names_the_rival_rate_against_its_reference(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _referenced(tight())
    current = _on_a_slow_runner(tight(), *QUOTE)
    current["meta"]["shards"] = [{"rungs": [1, 2], "job_concurrency": [1, 4], "machine": "AMD EPYC 7763 64-Core Processor, 4 CPUs and 15.6 GiB"}]
    _check(tmp_path, current, baseline)
    line = next(line for line in capsys.readouterr().out.splitlines() if "rung 1 POST /api/quote" in line)
    assert "FastAPI 502 requests/s, 50% of its reference 1,005: a slow runner" in line
    assert "on AMD EPYC 7763 64-Core Processor" in line


def test_a_job_row_names_the_rung_6_shard_s_runner(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = _referenced(tight())
    current = tight()
    current["jobs"]["concurrency 4"]["bast"] = job_runs(100, 101)
    current["meta"]["shards"] = [  # as merged: every shard's meta names both job concurrencies
        {"rungs": [1, 2, 3], "job_concurrency": [1, 4], "machine": "CPU A, 4 CPUs and 16 GiB"},
        {"rungs": [6], "job_concurrency": [4], "machine": "CPU B, 4 CPUs and 16 GiB"},
        {"rungs": [6], "job_concurrency": [1], "jobs_only": True, "machine": "CPU C, 4 CPUs and 16 GiB"},
    ]
    _check(tmp_path, current, baseline)
    line = next(line for line in capsys.readouterr().out.splitlines() if "jobs concurrency 4" in line)
    assert line.endswith("on CPU B (4 CPUs))")


def test_a_shard_on_a_slow_runner_still_asks_for_a_second_attempt(tmp_path: Path) -> None:
    baseline = _referenced(tight())
    now, base = tmp_path / "now.json", tmp_path / "base.json"
    now.write_text(json.dumps(_on_a_slow_runner(tight(), *QUOTE)))
    base.write_text(json.dumps(baseline))
    assert report.main(["check", "--shard", str(now), str(base)]) == 3


def test_the_committed_baseline_has_a_reference_rate_for_every_row() -> None:
    baseline = json.loads((Path(__file__).parents[2] / "bench" / "ladder" / "baseline.json").read_text())
    rows = sorted(report._keys(baseline) | report._job_keys(baseline), key=report._order)
    why = "a re-baseline dropped meta.reference_rates: copy them, and their meta.sources entry, from the old baseline"
    assert rows and all(report.reference_rate(baseline, key) for key in rows), why
    assert set(baseline["meta"]["reference_rates"]) == {report._label(key) for key in rows}  # no stray or misspelt row


def test_every_rung_is_in_the_committed_baseline_or_listed_as_new() -> None:
    baseline = json.loads((Path(__file__).parents[2] / "bench" / "ladder" / "baseline.json").read_text())
    measured = set(baseline["results"])
    assert measured | report.UNBASELINED == {str(rung) for rung in common.RUNGS}
    assert not measured & report.UNBASELINED, "in the baseline, so gated: take it out of UNBASELINED"


# --- `triage`: which shards the `retry` job measures once more (bench.yml), by the same rule as `check --shard`'s exit 3


def _shard_folder(tmp_path: Path, name: str, data: dict[str, Any] | None, info: dict[str, Any] | None = None) -> Path:
    folder = tmp_path / "shards" / f"bench-results-{name}"
    folder.mkdir(parents=True)
    if data is not None:
        (folder / "bench-results.json").write_text(json.dumps(data))
    (folder / "shard.json").write_text(json.dumps(info or {"name": f"shard {name}", "id": name, "args": f"--rungs {name}"}))
    return folder


def _triage(tmp_path: Path, baseline: dict[str, Any], *folders: Path) -> tuple[int, list[dict[str, Any]]]:
    base, out = tmp_path / "base.json", tmp_path / "matrix.json"
    base.write_text(json.dumps(baseline))
    code = report.main(["triage", str(base), *map(str, folders), "--matrix", str(out)])
    return code, json.loads(out.read_text())["include"]


def test_triage_lists_only_the_shards_whose_sole_trouble_is_too_slow_rows(tmp_path: Path) -> None:
    baseline = tight()
    slow = _shard_folder(tmp_path, "slow", _halve(tight(), *QUOTE))
    clean = _shard_folder(tmp_path, "clean", tight())
    broken_data = _halve(tight(), *QUOTE)
    broken_data["meta"] |= {"partial": True, "error": "boom"}
    broken = _shard_folder(tmp_path, "broken", broken_data)
    missing = _shard_folder(tmp_path, "missing", None)  # the shard left only its partial file, or nothing
    code, legs = _triage(tmp_path, baseline, slow, clean, broken, missing)
    assert code == 0
    assert legs == [{"name": "shard slow", "id": "slow", "args": "--rungs slow"}]


def test_triage_of_clean_shards_is_an_empty_matrix(tmp_path: Path) -> None:
    code, legs = _triage(tmp_path, tight(), _shard_folder(tmp_path, "a", tight()))
    assert (code, legs) == (0, [])


def test_triage_agrees_with_check_shard_exit_3(tmp_path: Path) -> None:
    noisy = tight()
    noisy["results"]["1"]["POST /api/quote"]["bast"]["runs"] = [run(400, 1, 1), run(500, 1, 1), run(700, 1, 1)]
    errors = _halve(tight(), *QUOTE)
    for r in errors["results"]["2"]["GET /api/orders?first=25"]["bast"]["runs"]:
        r["status"] = {"200": 50, "500": 50}
    cases = {
        "clean": (tight(), tight()),
        "slow": (tight(), _halve(tight(), *QUOTE)),
        "noisy": (tight(), noisy),
        "errors": (tight(), errors),
        "slow-runner": (_referenced(tight()), _on_a_slow_runner(tight(), *QUOTE)),
        "provisional": (_provisional(tight()), _halve(tight(), *QUOTE)),
    }
    for name, (baseline, data) in cases.items():
        folder = _shard_folder(tmp_path / name, name, data)
        _, legs = _triage(tmp_path / name, baseline, folder)
        now, base = tmp_path / name / "now.json", tmp_path / name / "check-base.json"
        now.write_text(json.dumps(data))
        base.write_text(json.dumps(baseline))
        assert bool(legs) == (report.main(["check", "--shard", str(now), str(base)]) == 3), name


def test_triage_refuses_a_shard_file_that_is_not_a_leg(tmp_path: Path) -> None:
    bad_id = _shard_folder(tmp_path, "x", _halve(tight(), *QUOTE), {"name": "x", "id": "../x", "args": "--rungs 1"})
    no_args = _shard_folder(tmp_path, "y", _halve(tight(), *QUOTE), {"name": "y", "id": "y"})
    base, out = tmp_path / "base.json", tmp_path / "matrix.json"
    base.write_text(json.dumps(tight()))
    assert report.main(["triage", str(base), str(bad_id), str(no_args), "--matrix", str(out)]) == 1
    assert json.loads(out.read_text())["include"] == []


def test_triage_matrix_is_one_line(tmp_path: Path) -> None:
    _triage(tmp_path, tight(), _shard_folder(tmp_path, "slow", _halve(tight(), *QUOTE)))
    assert "\n" not in (tmp_path / "matrix.json").read_text().strip()  # it goes to $GITHUB_OUTPUT as one line


@pytest.mark.parametrize("content", ["{not json", "[]", "null", json.dumps({"meta": {"kind": "cache"}, "results": {}})])
def test_triage_skips_unreadable_or_cache_results(tmp_path: Path, content: str) -> None:
    folder = _shard_folder(tmp_path, "odd", None)
    (folder / "bench-results.json").write_text(content)
    assert _triage(tmp_path, tight(), folder) == (0, [])


def test_triage_against_a_cache_baseline_measures_nothing_again(tmp_path: Path) -> None:
    baseline = tight()
    baseline["meta"]["kind"] = "cache"
    assert _triage(tmp_path, baseline, _shard_folder(tmp_path, "slow", _halve(tight(), *QUOTE))) == (0, [])
