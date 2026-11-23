"""Mock-сервисы: поведение, журналы JSONL, разные порты, подстановка URL."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from bench.harness import services
from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner
from bench.harness.sandbox import substitute_services

from _taskfactory import make_task


def _fetch(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_release_api_journal(tmp_path):
    with services.ReleaseApi(tmp_path / "release.jsonl") as service:
        status, body = _fetch(service.url + "/latest")
        assert status == 200
        assert json.loads(body)["version"] == "2.3.1"

        journal = service.read_journal()
        assert len(journal) == 1
        entry = journal[0]
        assert set(entry) >= {"ts", "method", "path", "status"}
        assert entry["method"] == "GET"
        assert entry["path"] == "/latest"
        assert entry["status"] == 200
        assert entry["ts"]


def test_site_serves_two_pages(tmp_path):
    with services.Site(tmp_path / "site.jsonl") as service:
        index_status, index_body = _fetch(service.url + "/")
        next_status, next_body = _fetch(service.url + "/next")

        assert index_status == 200 and "Мок-сайт" in index_body.decode("utf-8")
        assert next_status == 200 and "Вторая страница" in next_body.decode("utf-8")
        assert [row["path"] for row in service.read_journal()] == ["/", "/next"]


def test_flaky_api_fails_twice_then_succeeds(tmp_path):
    with services.FlakyApi(tmp_path / "flaky.jsonl") as service:
        statuses = [_fetch(service.url + "/check")[0] for _ in range(3)]

        assert statuses == [500, 500, 200]
        assert [row["status"] for row in service.read_journal()] == [500, 500, 200]


def test_paged_api_two_pages(tmp_path):
    with services.PagedApi(tmp_path / "paged.jsonl") as service:
        first_status, first_body = _fetch(service.url + "/items?page=1")
        second_status, second_body = _fetch(service.url + "/items?page=2")
        missing_status, _ = _fetch(service.url + "/items?page=3")

        assert first_status == 200 and json.loads(first_body)["next"] == 2
        assert second_status == 200 and json.loads(second_body)["next"] is None
        assert missing_status == 404


def test_parallel_services_get_distinct_ports_and_journals(tmp_path):
    first = services.ServiceManager(tmp_path / "a")
    second = services.ServiceManager(tmp_path / "b")
    try:
        first_handle = first.start(["site"])["site"]
        second_handle = second.start(["site"])["site"]

        assert first_handle.url != second_handle.url
        assert first_handle.journal_path != second_handle.journal_path

        _fetch(first_handle.url + "/")
        _fetch(second_handle.url + "/")

        first_lines = first_handle.journal_path.read_text(encoding="utf-8").splitlines()
        second_lines = second_handle.journal_path.read_text(encoding="utf-8").splitlines()
        assert len(first_lines) == 1 and len(second_lines) == 1
    finally:
        first.stop()
        second.stop()


def test_manager_environment_exports_urls_and_journals(tmp_path):
    manager = services.ServiceManager(tmp_path / "env")
    try:
        manager.start(["flaky_api"])
        env = manager.environment()

        assert env["BENCH_SERVICE_FLAKY_API_URL"].startswith("http://127.0.0.1:")
        assert env["BENCH_SERVICE_FLAKY_API_JOURNAL"].endswith("flaky_api.jsonl")
    finally:
        manager.stop()


def test_substitute_services_replaces_placeholders():
    text = "открой {{SITE_URL}}/ и спроси {{FLAKY_API_URL}}/check"
    urls = {"site": "http://127.0.0.1:1111", "flaky_api": "http://127.0.0.1:2222"}

    result = substitute_services(text, urls)

    assert result == "открой http://127.0.0.1:1111/ и спроси http://127.0.0.1:2222/check"
    assert "{{" not in result


def test_runner_starts_services_and_passes_env_to_validator(tmp_path):
    validate_body = (
        "import json, os, sys\n"
        "url = os.environ.get('BENCH_SERVICE_SITE_URL', '')\n"
        "journal = os.environ.get('BENCH_SERVICE_SITE_JOURNAL', '')\n"
        "ok = bool(url) and os.path.isfile(journal)\n"
        "print(json.dumps({'pass': ok, 'reasons': [] if ok else ['service env missing'],"
        " 'checks': {'url': url, 'journal': journal}}))\n"
        "sys.exit(0 if ok else 1)\n"
    )
    task = make_task(
        tmp_path,
        protected=[],
        fake_files={"ok.txt": "1"},
        services=["site"],
        validate_body=validate_body,
    )
    config = load_config(bench_dir() / "config.yaml")
    runner = Runner(config, bench_dir=bench_dir(), results_dir=tmp_path / "results")

    rows = runner.run(["fake"], [task], k=1, run_id="services-run")

    row = rows[0]
    assert row["pass"] is True
    assert row["checks"]["url"].startswith("http://127.0.0.1:")
    assert row["checks"]["journal"].endswith("site.jsonl")
