"""Изоляция повторов: грязь первого прогона не попадает во второй."""

from __future__ import annotations

from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner
from bench.harness.tasks import load_task


def test_repeats_are_isolated(tmp_path):
    bench = bench_dir()
    config = load_config(bench / "config.yaml")
    task = load_task(bench / "tasks" / "T1_files")
    runner = Runner(config, bench_dir=bench, results_dir=tmp_path)

    runner.run(["fake"], [task], k=1, run_id="iso-run")
    rep1_work = runner.runs_dir / "iso-run" / "fake" / "T1_files" / "rep1" / "work"
    (rep1_work / "leftover.txt").write_text("мусор первого прогона", encoding="utf-8")

    runner.run(["fake"], [task], k=2, run_id="iso-run")
    rep2_work = runner.runs_dir / "iso-run" / "fake" / "T1_files" / "rep2" / "work"

    assert rep2_work.is_dir()
    assert not (rep2_work / "leftover.txt").exists()
    assert (rep2_work / "sum.txt").read_text(encoding="utf-8").strip() == "100"
    assert rep1_work != rep2_work


def test_generation_is_reproducible(tmp_path):
    bench = bench_dir()
    task = load_task(bench / "tasks" / "T1_files")
    config = load_config(bench / "config.yaml")
    runner = Runner(config, bench_dir=bench, results_dir=tmp_path)

    runner.run(["fake"], [task], k=1, run_id="gen-a")
    runner.run(["fake"], [task], k=1, run_id="gen-b")

    def snapshot(run_id: str) -> dict[str, bytes]:
        work = runner.runs_dir / run_id / "fake" / "T1_files" / "rep1" / "work"
        return {
            path.relative_to(work).as_posix(): path.read_bytes()
            for path in sorted(work.rglob("*"))
            if path.is_file()
        }

    assert snapshot("gen-a") == snapshot("gen-b")
