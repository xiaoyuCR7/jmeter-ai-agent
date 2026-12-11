import asyncio
import io

import pytest
from fastapi import HTTPException, UploadFile
from pydantic import ValidationError

from app.api import data_routes, mcp_routes
from app.services import requirements


def test_data_routes_rejects_degenerate_csv_name_and_non_csv_preview(tmp_path, monkeypatch):
    monkeypatch.setattr(data_routes, "TEST_DATA_DIR", str(tmp_path))
    proj = tmp_path / "default"
    proj.mkdir()

    # Non-CSV file inside TEST_DATA_DIR must be rejected by preview_csv.
    txt_file = proj / "notes.txt"
    txt_file.write_text("hello,world\n1,2\n", encoding="utf-8")
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(data_routes.preview_csv(filepath=str(txt_file), rows=5))
    assert exc_info.value.status_code == 400

    # Degenerate sanitized filename like "...csv" or control char must be rejected.
    for bad_name in ("...csv", "   .csv", "bad\x07.csv"):
        upload = UploadFile(filename=bad_name, file=io.BytesIO(b"a,b\n1,2\n"))
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(data_routes.upload_csv(file=upload, project_id="default"))
        assert exc_info.value.status_code == 400


def test_requirements_rejects_non_finite_value_and_handles_non_list_items(tmp_path):
    with pytest.raises(ValidationError):
        requirements.RequirementItem(
            id="R1",
            metric="p95",
            operator="lte",
            value=float("nan"),
        )
    with pytest.raises(ValidationError):
        requirements.RequirementItem(
            id="R2",
            metric="p95",
            operator="lte",
            value=float("inf"),
        )

    class FakeAdapter:
        async def chat(self, *args, **kwargs):
            return '{"items": "none", "load_profile": {}, "assumptions": []}'

    extracted = asyncio.run(requirements.extract_requirements("P95 < 500ms", FakeAdapter()))
    assert extracted.items == []

    # JMX with NaN throughput timer must not produce NaN cap.
    jmx = tmp_path / "nan_timer.jmx"
    jmx.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<jmeterTestPlan>
  <hashTree>
    <ConstantThroughputTimer enabled="true">
      <doubleProp><name>throughput</name><value>NaN</value></doubleProp>
    </ConstantThroughputTimer>
    <PreciseThroughputTimer enabled="true">
      <doubleProp name="throughput">Infinity</doubleProp>
      <longProp name="throughputPeriod">60</longProp>
    </PreciseThroughputTimer>
  </hashTree>
</jmeterTestPlan>""",
        encoding="utf-8",
    )
    assert requirements.throughput_cap(str(jmx)) is None


def test_mcp_streamable_http_passes_stripped_session_id(monkeypatch):
    seen_session_ids = []

    async def fake_handle_request(raw_body: bytes, session_id: str):
        seen_session_ids.append(session_id)
        return {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}

    monkeypatch.setattr(mcp_routes.mcp_server, "is_http_session_closed", lambda _sid: False)
    monkeypatch.setattr(mcp_routes.mcp_server, "handle_request", fake_handle_request)

    class FakeRequest:
        headers = {"mcp-session-id": "  sess-123  "}

        async def stream(self):
            yield b'{"jsonrpc":"2.0","id":1,"method":"ping"}'

        async def is_disconnected(self):
            return False

    resp = asyncio.run(mcp_routes.mcp_streamable_http(FakeRequest()))
    assert resp.status_code == 200
    assert seen_session_ids == ["sess-123"]
