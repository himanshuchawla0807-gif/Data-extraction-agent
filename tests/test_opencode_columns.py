import asyncio
import json

import pytest

from backend.config import Settings
from backend.providers import OpenCodeProvider, ProviderError


def test_split_columns_require_retry_for_each_document(monkeypatch):
    provider = OpenCodeProvider(Settings())
    partial = [{"Document Name": "a", "Risk Score": 0}, {"Document Name": "b", "Risk Rationale": "Low"}]
    complete = [{"Document Name": name, "Risk Score": 0, "Risk Rationale": "Low"} for name in ("a", "b")]
    responses = iter([partial, complete])
    monkeypatch.setattr(provider, "_run_opencode", lambda *args: json.dumps({"rows": next(responses)}))
    documents = [{"file_name": name} for name in ("a", "b")]
    assert asyncio.run(provider.extract(documents, [], "risk score")) == complete


def test_incomplete_strict_retry_raises_instead_of_returning_wrong_table(monkeypatch):
    provider = OpenCodeProvider(Settings())
    attempts = []

    def respond(*args):
        attempts.append(args)
        return '{"rows":[{"Document Name":"a","Revenue":120}]}'

    monkeypatch.setattr(provider, "_run_opencode", respond)
    with pytest.raises(ProviderError, match="required columns"):
        asyncio.run(provider.extract([{"file_name": "a"}], [], "summary"))
    assert len(attempts) == 2


def test_complete_normalized_columns_do_not_require_retry(monkeypatch):
    provider = OpenCodeProvider(Settings())
    rows = [{"Document Name": "a", "risk-score": 0, "RISK RATIONALE": "Low"}]
    responses = iter([rows])
    monkeypatch.setattr(provider, "_run_opencode", lambda *args: json.dumps({"rows": next(responses)}))
    assert asyncio.run(provider.extract([{"file_name": "a"}], [], "risk score")) == rows
