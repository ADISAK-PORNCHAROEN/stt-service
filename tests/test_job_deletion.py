from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from stt_services.api.app import create_app
from stt_services.application.job_errors import JobNotFound
from stt_services.infrastructure.sqlite_job_repository import SQLiteJobRepository
from stt_services.workers.job_worker import Worker

DELETE_TOKEN = "test-only-delete-token-for-isolated-tests"
AUTH_HEADERS = {"Authorization": f"Bearer {DELETE_TOKEN}"}


def configured_settings(settings):
    return settings.model_copy(update={"delete_token": SecretStr(DELETE_TOKEN)})


def submit(client: TestClient, wav_bytes: bytes) -> str:
    response = client.post("/jobs", files={"file": ("recording.wav", wav_bytes, "audio/wav")})
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


@pytest.mark.parametrize("failed", [False, True])
def test_delete_terminal_job_removes_managed_data_and_row_but_keeps_external_data(
    settings, engine_factory, wav_bytes, tmp_path, failed
):
    configured = configured_settings(settings)
    external_result = tmp_path / "cli-result"
    external_result.mkdir()
    sentinel = external_result / "transcript.txt"
    sentinel.write_text("keep this CLI-owned result", encoding="utf-8")

    def failing_factory(config):
        class FailingEngine:
            def transcribe(self, path):
                raise RuntimeError("private engine detail")

        return FailingEngine()

    with TestClient(create_app(configured)) as client:
        job_id = submit(client, wav_bytes)
        factory = failing_factory if failed else engine_factory
        with Worker(configured, factory) as worker:
            assert worker.run_once()
        expected_status = "failed" if failed else "succeeded"
        assert client.get(f"/jobs/{job_id}").json()["status"] == expected_status
        job_directory = settings.jobs_dir / job_id
        assert job_directory.is_dir()

        response = client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)

        assert response.status_code == 204
        assert response.content == b""
        assert SQLiteJobRepository(configured).get(job_id) is None
        assert not job_directory.exists()
        assert sentinel.read_text(encoding="utf-8") == "keep this CLI-owned result"


def test_delete_rejects_queued_job_without_removing_its_input(settings, wav_bytes):
    configured = configured_settings(settings)
    with TestClient(create_app(configured)) as client:
        job_id = submit(client, wav_bytes)
        input_path = settings.jobs_dir / job_id / "input.wav"

        response = client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)

        assert response.status_code == 409
        assert response.json()["error"]["code"] == "result_unavailable"
        assert client.get(f"/jobs/{job_id}").json()["status"] == "queued"
        assert input_path.read_bytes() == wav_bytes


def test_delete_rejects_running_job_while_worker_uses_input(settings, engine_factory, wav_bytes):
    configured = configured_settings(settings)
    entered, release = Event(), Event()
    delegate = engine_factory(configured)

    class BlockingEngine:
        def transcribe(self, path):
            entered.set()
            assert release.wait(timeout=10), "Test did not release inference"
            return delegate.transcribe(path)

    with TestClient(create_app(configured)) as client:
        job_id = submit(client, wav_bytes)
        input_path = settings.jobs_dir / job_id / "input.wav"
        with Worker(configured, lambda config: BlockingEngine()) as worker:
            with ThreadPoolExecutor(max_workers=1) as pool:
                running = pool.submit(worker.run_once)
                try:
                    assert entered.wait(timeout=10)
                    response = client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)
                    assert response.status_code == 409
                    assert client.get(f"/jobs/{job_id}").json()["status"] == "running"
                    assert input_path.read_bytes() == wav_bytes
                finally:
                    release.set()
                assert running.result(timeout=10)


def test_delete_conflicts_with_an_active_result_lease(settings, engine_factory, wav_bytes):
    configured = configured_settings(settings)
    with TestClient(create_app(configured)) as client:
        job_id = submit(client, wav_bytes)
        with Worker(configured, engine_factory) as worker:
            assert worker.run_once()

        repository = SQLiteJobRepository(configured)
        lease = repository.try_acquire_lease(job_id)
        assert lease is not None
        try:
            response = client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)
            assert response.status_code == 409
            assert repository.get(job_id) is not None
            assert (settings.jobs_dir / job_id / "result" / "transcript.json").is_file()
        finally:
            lease.release()

        assert client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS).status_code == 204


def test_delete_filesystem_failure_keeps_row_and_can_be_retried(
    settings, engine_factory, wav_bytes, monkeypatch
):
    configured = configured_settings(settings)
    with TestClient(create_app(configured)) as client:
        job_id = submit(client, wav_bytes)
        with Worker(configured, engine_factory) as worker:
            assert worker.run_once()

        job_directory = settings.jobs_dir / job_id
        original_remove = SQLiteJobRepository._remove

        def fail_once(self, path):
            if path == job_directory:
                raise OSError("private filesystem detail")
            original_remove(self, path)

        monkeypatch.setattr(SQLiteJobRepository, "_remove", fail_once)
        response = client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "service_unavailable"
        assert "private filesystem detail" not in response.text
        assert SQLiteJobRepository(configured).get(job_id) is not None
        assert job_directory.is_dir()

        monkeypatch.setattr(SQLiteJobRepository, "_remove", original_remove)
        assert client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS).status_code == 204
        assert SQLiteJobRepository(configured).get(job_id) is None
        assert not job_directory.exists()


@pytest.mark.parametrize("job_id", ["missing", "../outside", "f" * 32])
def test_delete_unknown_or_invalid_job_returns_not_found(settings, job_id):
    configured = configured_settings(settings)
    outside = settings.data_dir.parent / "outside"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("outside managed storage", encoding="utf-8")

    with TestClient(create_app(configured)) as client:
        response = client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)

    assert response.status_code == 404
    assert sentinel.read_text(encoding="utf-8") == "outside managed storage"


def test_repository_rejects_non_generated_ids_before_building_delete_paths(settings, tmp_path):
    repository = SQLiteJobRepository(settings)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("outside managed storage", encoding="utf-8")

    with pytest.raises(JobNotFound):
        repository.delete_terminal("../outside")

    assert sentinel.read_text(encoding="utf-8") == "outside managed storage"


def test_delete_requires_bearer_token_and_does_not_echo_it(settings, engine_factory, wav_bytes):
    configured = configured_settings(settings)
    with TestClient(create_app(configured)) as client:
        job_id = submit(client, wav_bytes)
        with Worker(configured, engine_factory) as worker:
            assert worker.run_once()

        for headers in (
            {},
            {"Authorization": "Bearer wrong-token-value"},
            [(b"Authorization", b"Bearer " + b"\xff" * 32)],
        ):
            response = client.delete(f"/jobs/{job_id}", headers=headers)
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"
            assert DELETE_TOKEN not in response.text
            assert SQLiteJobRepository(configured).get(job_id) is not None
            assert (settings.jobs_dir / job_id).is_dir()

        response = client.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)
        assert response.status_code == 204


@pytest.mark.parametrize("secret", [None, SecretStr("weak")])
def test_delete_is_disabled_without_a_strong_secret(settings, engine_factory, wav_bytes, secret):
    configured = configured_settings(settings)
    with TestClient(create_app(configured)) as client:
        job_id = submit(client, wav_bytes)
        with Worker(configured, engine_factory) as worker:
            assert worker.run_once()

    disabled = settings.model_copy(update={"delete_token": secret})
    with TestClient(create_app(disabled)) as client_without_secret:
        response = client_without_secret.delete(f"/jobs/{job_id}", headers=AUTH_HEADERS)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
    assert DELETE_TOKEN not in response.text
    assert SQLiteJobRepository(settings).get(job_id) is not None
    assert (settings.jobs_dir / job_id).is_dir()
