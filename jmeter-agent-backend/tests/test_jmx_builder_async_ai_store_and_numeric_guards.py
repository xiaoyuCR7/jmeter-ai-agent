"""Regression tests for JMX LoopController.loops=-1, async AI store/context offloading, and numeric guards."""
from __future__ import annotations

import asyncio
import math
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.ai.adapters.base import BaseAIAdapter
from app.services.ai.agent.tools import evidence as evidence_tools
from app.services.ai.agents.watchdog_agent import WatchdogAgent
from app.services.ai.agents.workflow_agent import _Draft, save_plans_tool
from app.services.jmeter.jmx_builder import _build_thread_group_properties
from app.services.jmeter.live_stats import LiveStats
from app.services.jmeter.resource_monitor import ResourceMonitor


def test_jmx_builder_writes_minus_one_for_continue_forever():
    """LoopController.loops must be '-1' when loops is -1 or '-1' (continue_forever=True)."""
    for raw_loops in (-1, '-1'):
        tg = ET.Element('ThreadGroup')
        _build_thread_group_properties(tg, {'loops': raw_loops})
        cf = tg.find(".//boolProp[@name='LoopController.continue_forever']")
        lp = tg.find(".//stringProp[@name='LoopController.loops']")
        assert cf is not None and cf.text == 'true'
        assert lp is not None and lp.text == '-1'

    tg_fixed = ET.Element('ThreadGroup')
    _build_thread_group_properties(tg_fixed, {'loops': 5})
    assert tg_fixed.find(".//boolProp[@name='LoopController.continue_forever']").text == 'false'
    assert tg_fixed.find(".//stringProp[@name='LoopController.loops']").text == '5'


def test_live_stats_normalizes_invalid_planned_seconds():
    """LiveStats.__init__ must coerce bool, non-numeric, non-finite, and <=0 planned_seconds to None."""
    for bad in (None, True, False, 0, -10, math.nan, math.inf, -math.inf, '60'):
        ls = LiveStats(planned_seconds=bad)
        assert ls.planned_seconds is None

    ls_ok = LiveStats(planned_seconds=60)
    assert ls_ok.planned_seconds == 60.0


def test_base_adapter_set_context_window_guards_invalid_values():
    """set_context_window must ignore bool, non-numeric, non-finite, and <=0 values."""
    class _DummyAdapter(BaseAIAdapter):
        async def generate(self, *args, **kwargs):
            return ''

        async def chat(self, *args, **kwargs):
            return ''

        async def chat_stream(self, *args, **kwargs):
            yield ''

        async def test_connection(self):
            return {'ok': True}

    adapter = _DummyAdapter(api_key='k', model='m', max_tokens=4096)
    for bad in (None, True, False, 0, -100, math.nan, math.inf, '8192'):
        adapter.set_context_window(bad)
        assert adapter.context_window is None
        assert adapter.max_tokens == 4096

    adapter.set_context_window(32768)
    assert adapter.context_window == 32768
    assert adapter.max_tokens == 32768


@pytest.mark.asyncio
async def test_resource_monitor_rejects_bool_and_non_finite():
    """wait_until_safe and start_monitoring must reject bool and non-finite numeric arguments."""
    mon = ResourceMonitor()
    for kwargs in (
        {'timeout': True, 'check_interval': 1.0},
        {'timeout': 1.0, 'check_interval': False},
        {'timeout': 1.0, 'check_interval': 0.5, 'cpu_threshold': True},
        {'timeout': 1.0, 'check_interval': 0.5, 'cpu_threshold': math.nan},
        {'timeout': 1.0, 'check_interval': 0.5, 'memory_threshold': False},
        {'timeout': 1.0, 'check_interval': 0.5, 'memory_threshold': math.inf},
    ):
        with pytest.raises(ValueError):
            await mon.wait_until_safe(**kwargs)

    for bad_interval in (True, False, math.nan, math.inf, 0, -1.0):
        with pytest.raises(ValueError):
            await mon.start_monitoring(interval=bad_interval)


@pytest.mark.asyncio
async def test_workflow_save_plans_handles_create_project_error():
    """save_plans must return structured error instead of KeyError when create_project fails."""
    draft = _Draft()
    with patch(
        'app.services.ai.agent.tools.project.create_project',
        AsyncMock(return_value={'error': 'Invalid base_url'}),
    ):
        tool = save_plans_tool(draft)
        res = await tool.handler(plans=[], project={'name': 'Demo', 'base_url': 'bad'})

    assert res['error'] == 'Invalid base_url'
    assert res['error_category'] == 'input_error'
    assert not draft.project_id


@pytest.mark.asyncio
async def test_evidence_and_watchdog_fallback_use_peek_execution():
    """evidence.py and watchdog_agent.py must fall back to store.peek_execution, not store.get_execution."""
    peek_calls = []

    class _FakeStore:
        async def get_execution_full(self, _eid: str):
            raise RuntimeError('db down')

        def get_execution(self, _eid: str):
            raise AssertionError('store.get_execution must not be called on event loop')

        def peek_execution(self, eid: str):
            peek_calls.append(eid)
            return None

    with patch('app.services.storage.store', _FakeStore()):
        with pytest.raises(RuntimeError):
            await evidence_tools.get_execution_evidence('exec_123')
    assert peek_calls == ['exec_123']

    peek_calls.clear()
    agent = WatchdogAgent()
    with patch('app.services.ai.agents.watchdog_agent.store', _FakeStore()):
        with pytest.raises(LookupError):
            await agent.investigate('exec_456', deterministic_only=True)
    assert peek_calls == ['exec_456']


@pytest.mark.asyncio
async def test_analysis_context_recall_offloads_run_context():
    """_recall must offload run_context(execution) via asyncio.to_thread."""
    from app.services.ai import analysis_context

    to_thread_funcs = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        to_thread_funcs.append(func)
        return await real_to_thread(func, *args, **kwargs)

    fake_exec = SimpleNamespace(
        id='exec_789',
        project_id='proj_1',
        test_plan_id='plan_1',
        context_snapshot={},
        summary=SimpleNamespace(per_label={}),
    )
    with patch.object(analysis_context, 'run_context', return_value={
        'project_id': 'proj_1',
        'load': {},
        'environment_fingerprint': '',
    }) as mock_rc, \
         patch('app.services.ai.analysis_context.asyncio.to_thread', side_effect=_spy_to_thread), \
         patch.object(analysis_context, 'recent_facts', AsyncMock(return_value=[])), \
         patch('app.services.ai.analysis_context.fact_ledger.get_facts_for_module_version', AsyncMock(return_value=[])), \
         patch('app.services.ai.memory.experience.search', AsyncMock(return_value=[])), \
         patch('app.services.ai.analysis_context.fact_ledger.get_project_facts', AsyncMock(return_value=[])), \
         patch('app.services.ai.analysis_context.hypothesis_ledger.list_for_project', AsyncMock(return_value=[])):
        await analysis_context._recall(fake_exec)

    assert mock_rc in to_thread_funcs
