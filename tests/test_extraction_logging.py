import asyncio
import logging

import pytest

from backend import api
from backend.auth import principal_id
from backend.config import Settings
from backend.providers import OpenCodeProvider, ProviderError
from backend.storage import SessionStore


def test_failed_extraction_logs_counts_without_request_or_response(tmp_path, caplog, monkeypatch):
    settings = Settings(local_storage_dir=tmp_path, session_store=tmp_path / "sessions.json",
                        local_embedding_dir=tmp_path / "embeddings")
    provider = OpenCodeProvider(settings)
    store = SessionStore(settings)
    token = principal_id.set("owner")
    caplog.set_level(logging.INFO, logger="data_extraction")
    query, field, raw = "private prompt", "private label", "private response"
    monkeypatch.setattr(store, "extract_texts", lambda *args, **kwargs: [])
    monkeypatch.setattr(provider, "_attachment_paths", lambda *args: [tmp_path / "file.txt"])
    monkeypatch.setattr(provider, "_write_task_file", lambda *args: tmp_path / "task.txt")
    monkeypatch.setattr(provider, "_run_opencode", lambda *args: raw)

    async def fail(*args):
        raise ProviderError(raw)

    monkeypatch.setattr(api, "run_extraction_workflow", fail)
    try:
        store.get_or_create("case")
        provider._build_run_args([], [field], query)
        with pytest.raises(ProviderError):
            asyncio.run(provider.extract([], [field], query))
        asyncio.run(api.run_and_stream_extraction("case", [field], query, settings, store))
        assert "provider.parse_failed" in caplog.text
        assert "extract.ws.failed" in caplog.text
        for private in (query, field, raw):
            assert private not in caplog.text
    finally:
        principal_id.reset(token)
