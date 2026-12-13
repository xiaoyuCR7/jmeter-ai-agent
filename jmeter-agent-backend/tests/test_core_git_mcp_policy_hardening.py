import logging
import os
import xml.etree.ElementTree as ET
from unittest.mock import patch

import pytest

from app.core import local_access, logging_setup
from app.services import policy


def test_logging_setup_allows_bare_relative_log_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logging_setup.settings, "LOG_FILE", "bare-agent.log")
    try:
        logging_setup.configure_logging()
        assert (tmp_path / "bare-agent.log").exists()
    finally:
        monkeypatch.setattr(logging_setup.settings, "LOG_FILE", "off")
        logging_setup.configure_logging()
        logger = logging.getLogger("app")
        for h in list(logger.handlers):
            if getattr(h, logging_setup._MARK, False):
                logger.removeHandler(h)
                h.close()


def test_local_access_cleans_temp_file_on_replace_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(local_access.settings, "BASE_DIR", str(tmp_path))
    local_access.clear_token_cache()

    with (
        patch("app.core.local_access.os.link", side_effect=OSError("unsupported")),
        patch("app.core.local_access.os.replace", side_effect=OSError("disk full")),
    ):
        with pytest.raises(OSError, match="disk full"):
            local_access.get_token()

    leftover = [f for f in os.listdir(tmp_path) if f.startswith(".local_access_")]
    assert leftover == []


def test_policy_inspect_thread_groups_rejects_unicode_superscript_digits():
    xml = '''<jmeterTestPlan>
      <hashTree>
        <ThreadGroup enabled="true">
          <stringProp name="ThreadGroup.num_threads">²</stringProp>
          <boolProp name="ThreadGroup.scheduler">true</boolProp>
          <stringProp name="ThreadGroup.duration">³</stringProp>
          <stringProp name="ThreadGroup.delay">0</stringProp>
        </ThreadGroup>
      </hashTree>
    </jmeterTestPlan>'''
    root = ET.fromstring(xml)
    total, unresolved, max_sched, unbounded, groups = policy._inspect_thread_groups(root)
    assert total == 0
    assert unresolved is True
    assert max_sched is None
    assert unbounded is True
    assert groups == 1


def test_policy_capacity_search_handles_huge_max_threads_without_overflow():
    ctx = policy._inspect_plan_context(
        "run_capacity_search",
        {
            "start_threads": 10,
            "max_threads": 10**400,
            "step_threads": 1,
            "duration_seconds": 60,
        },
        details={},
    )
    assert ctx.duration_seconds is not None
    assert ctx.duration_seconds > 0
