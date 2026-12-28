"""Tests de regresión para endurecimiento de seguridad, cuotas, limpieza y Stripe."""

import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app_service.config import get_settings
from app_service.main import create_app
from app_service.providers.database.models import Base, Job, Plan, User
from app_service.providers.queue.sync import SyncQueueProvider
from app_service.providers.storage.local import LocalStorageProvider
from app_service.services.billing import BillingService
from app_service.services.jobs import JobService, _sanitize_filename


def test_sanitize_filename_blocks_traversal():
    assert _sanitize_filename("../../etc/passwd") == "passwd"
    assert _sanitize_filename(r"C:\Users\evil\..\match.mp4") == "match.mp4"
    assert _sanitize_filename("...hidden.mp4") == "hidden.mp4"
    assert _sanitize_filename("") == "video.mp4"
    assert _sanitize_filename("mi partido (final).mp4") == "mi_partido_final_.mp4"


def test_jwt_secret_guard_blocks_production_default(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("JWT_SECRET", "dev-secret-change-me")
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setenv("QUEUE_BACKEND", "sync")
    monkeypatch.setenv("LOCAL_STORAGE_PATH", str(tmp_path / "storage"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/prod.db")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="JWT_SECRET"):
            create_app()
    finally:
        monkeypatch.setenv("APP_ENV", "local")
        get_settings.cache_clear()


def test_process_payload_cleans_tmp_dir_on_success_and_failure(tmp_path):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    storage = LocalStorageProvider(str(tmp_path / "storage"))
    workspace = tmp_path / "workspace"
    input_uri = storage.upload_bytes(b"fake-video", "inputs/sample.mp4")

    # 1) Éxito
    ok_runner = MagicMock()
    ok_runner.run.return_value = {"summary": {}, "total_frames_processed": 1}
    service = JobService(
        db_session_factory=factory,
        storage=storage,
        queue=SyncQueueProvider(),
        analysis_runner=ok_runner,
        local_workspace=str(workspace),
    )
    with factory() as db:
        db.add(Job(id="j-ok", status="pending", input_uri=input_uri))
        db.commit()
    service.process_payload({"job_id": "j-ok", "input_uri": input_uri, "config": {}})
    assert list(workspace.glob("job_j-ok_*")) == []

    # 2) Fallo
    bad_runner = MagicMock()
    bad_runner.run.side_effect = RuntimeError("boom")
    service.analysis_runner = bad_runner
    with factory() as db:
        db.add(Job(id="j-fail", status="pending", input_uri=input_uri))
        db.commit()
    service.process_payload({"job_id": "j-fail", "input_uri": input_uri, "config": {}})
    assert list(workspace.glob("job_j-fail_*")) == []


def test_stripe_webhook_allows_retry_after_transient_failure(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_dummy")
    get_settings.cache_clear()
    try:
        billing = BillingService(db_session_factory=factory)
        fake_stripe = MagicMock()
        fake_stripe.Webhook.construct_event.return_value = {
            "id": "evt_retry_1",
            "type": "customer.subscription.updated",
            "data": {"object": {"id": "sub_1", "customer": "cus_1"}},
        }
        monkeypatch.setattr(billing, "_stripe", lambda: fake_stripe)

        # Primer intento falla de forma transitoria
        monkeypatch.setattr(billing, "_sync_subscription", MagicMock(side_effect=RuntimeError("db blip")))
        with pytest.raises(RuntimeError, match="db blip"):
            billing.handle_webhook(b"{}", "sig")

        # Reintento de Stripe debe procesarse (no marcarse como duplicate)
        sync_ok = MagicMock()
        monkeypatch.setattr(billing, "_sync_subscription", sync_ok)
        res1 = billing.handle_webhook(b"{}", "sig")
        assert res1["status"] == "processed"
        assert sync_ok.call_count == 1

        # Tercer envío sí es duplicado
        res2 = billing.handle_webhook(b"{}", "sig")
        assert res2["status"] == "duplicate"
        assert sync_ok.call_count == 1
    finally:
        get_settings.cache_clear()
