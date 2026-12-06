import asyncio
import json
import re
import shutil
import subprocess
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.responses import JSONResponse, StreamingResponse

import config
import main
import model_capabilities as mc
from message_processing import create_gemini_prompt, resolve_tool_call_signature
from models import OpenAIMessage, OpenAIRequest
from signature_store import SKIP_VALIDATOR_SENTINEL
from upstreams import cookie_proxy, express_sdk


RETIRED_KEYS = {'prefill_mode', 'prefill_suppress_thinking', 'prefill_instruction',
                'inject_prefill', 'inject_prefill_for_image',
                'inject_system_instruction', 'safety_score'}


@pytest.fixture
def legacy_settings(isolated_state, request):
    mode = getattr(request, 'param', 'smart')
    retired = {'prefill_mode': mode, 'prefill_suppress_thinking': True,
               'prefill_instruction': 'SERVER_REWRITE', 'inject_prefill': 'SERVER_ASSISTANT',
               'inject_prefill_for_image': True,
               'inject_system_instruction': 'SERVER_SYSTEM_INJECT',
               'safety_score': True}
    isolated_state._state['settings'] = {
        **retired,
        'native_thinking_mode': 'request', 'thinking_g3_level': 'low',
        'express_location': '',
        'model_overrides': {'gemini-4-argon': retired, 'gemini-3.6-flash-image': retired},
    }
    return isolated_state


def caller_request(tail, stream, image):
    messages = [{'role': 'system', 'content': 'CALLER_SYSTEM'}, {'role': 'user', 'content': 'CALLER_USER'}]
    if tail == 'assistant':
        messages.append({'role': 'assistant', 'content': '  <thinking>\n  1. '})
    elif tail == 'assistant_parts':
        messages.append({'role': 'assistant', 'content': [{'type': 'text', 'text': '  <thinking>\n  1. '}]})
    return OpenAIRequest(model='gemini-3.6-flash-image' if image else 'gemini-4-argon',
                         stream=stream, reasoning_effort='high', messages=messages)


@pytest.mark.parametrize('legacy_settings', ['smart', 'minimal', 'keep_turn', 'off'], indirect=True)
@pytest.mark.parametrize('tail', ['user', 'assistant', 'assistant_parts'])
@pytest.mark.parametrize('stream,image', [(False, False), (True, False), (True, True)])
def test_studio_preserves_caller_messages_with_legacy_prefill_settings(
    monkeypatch, legacy_settings, tail, stream, image, capsys,
):
    monkeypatch.setattr(cookie_proxy, '_get_cookie_string', lambda: 'TEST_COOKIE')
    monkeypatch.setattr(cookie_proxy, '_get_project_id', lambda: 'TEST_PROJECT')
    monkeypatch.setattr(cookie_proxy, 'build_headers', lambda _: {'cookie': 'TEST_COOKIE'})
    monkeypatch.setattr(cookie_proxy, 'get_proxy_client_args', lambda: {'trust_env': False})
    monkeypatch.setattr(cookie_proxy, 'get_retry_settings', lambda: (0, 0))
    captured = []
    client_class = httpx.AsyncClient

    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={'results': [{'data': {'candidates': [{'content': {'parts': [{'text': 'actual reply'}]}, 'finishReason': 'STOP'}]}}]})

    monkeypatch.setattr(cookie_proxy.httpx, 'AsyncClient', lambda **kwargs: client_class(**kwargs, transport=httpx.MockTransport(handler)))
    request = caller_request(tail, stream, image)
    original = request.model_dump()

    async def scenario():
        response = await cookie_proxy.CookieProxyUpstream().chat_completions(
            request, SimpleNamespace(is_disconnected=AsyncMock(return_value=False)))
        if isinstance(response, StreamingResponse):
            return [frame async for frame in response.body_iterator]
        assert response.status_code == 200

    asyncio.run(scenario())
    assert request.model_dump() == original
    assert len(captured) == 1
    variables = captured[0]['variables']
    contents = variables['contents']
    assert [part['role'] for part in contents] == (['user', 'model'] if tail != 'user' else ['user'])
    assert contents[0]['parts'] == [{'text': 'CALLER_USER'}]
    if tail != 'user':
        assert contents[-1]['parts'] == [{'text': '  <thinking>\n  1. '}]
    assert variables['generationConfig']['thinkingConfig'] == {'thinkingLevel': 'HIGH', 'includeThoughts': True}
    assert 'SERVER_' not in json.dumps(variables)
    assert '预填充' not in capsys.readouterr().out


@pytest.mark.parametrize('legacy_settings', ['smart', 'minimal', 'keep_turn', 'off'], indirect=True)
@pytest.mark.parametrize('tail', ['user', 'assistant', 'assistant_parts'])
@pytest.mark.parametrize('stream,image', [(False, False), (True, False), (True, True)])
def test_express_preserves_caller_messages_with_legacy_prefill_settings(
    monkeypatch, legacy_settings, tail, stream, image, capsys,
):
    monkeypatch.setattr(express_sdk.genai, 'Client', Mock(return_value=SimpleNamespace()))
    monkeypatch.setattr(express_sdk, '_log_resolved_endpoint', lambda _: None)
    monkeypatch.setattr(express_sdk, 'get_http_options', lambda: {})
    execute = AsyncMock(return_value=JSONResponse(content={'ok': True}))
    monkeypatch.setattr(express_sdk, 'execute_gemini_call', execute)
    manager = SimpleNamespace(get_total_keys=lambda: 1,
                              get_express_record=lambda: {'key': 'TEST_KEY', 'project_id': 'TEST_PROJECT'})
    connection = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(express_key_manager=manager)))
    request = caller_request(tail, stream, image)
    original = request.model_dump()
    asyncio.run(express_sdk.ExpressSDKUpstream().chat_completions(request, connection))
    assert request.model_dump() == original
    args = execute.await_args.args
    assert args[4] is request
    assert args[4].model_dump() == original
    contents = args[2](request.messages)
    assert [part.role for part in contents] == (['user', 'model'] if tail != 'user' else ['user'])
    if tail != 'user':
        assert contents[-1].parts[0].text == '  <thinking>\n  1. '
    assert args[3]['thinking_config']['include_thoughts'] is True
    assert args[3]['thinking_config']['thinking_level'] == 'high'
    assert 'SERVER_' not in str(args[3])
    assert '预填充' not in capsys.readouterr().out


def test_retired_settings_are_ignored_by_defaults_and_ui(legacy_settings):
    assert RETIRED_KEYS.isdisjoint(config.DEFAULT_SETTINGS)
    assert RETIRED_KEYS.isdisjoint(config.PER_MODEL_KEYS)
    assert RETIRED_KEYS.isdisjoint(legacy_settings.get_settings())
    assert RETIRED_KEYS.isdisjoint(legacy_settings.get_effective_settings('gemini-4-argon'))
    assert all(key not in main.DASHBOARD_HTML for key in RETIRED_KEYS)
    assert '[预填充兼容]' not in main.DASHBOARD_HTML


def test_empty_messages_do_not_get_a_synthetic_user_instruction():
    assert create_gemini_prompt([]) == []
    assert create_gemini_prompt([SimpleNamespace(role='system', content='CALLER_SYSTEM', tool_calls=None)]) == []


def test_native_thinking_only_follows_explicit_parameters(legacy_settings):
    for tail in ('user', 'assistant'):
        request = caller_request(tail, False, False)
        settings = legacy_settings.get_effective_settings(request.model)
        assert mc.resolve_thinking(request.model, request, settings)['include_thoughts'] is True
        assert mc.resolve_thinking(request.model, request, settings)['level'] == 'high'


def test_dashboard_javascript_remains_valid_after_control_removal():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for JavaScript syntax validation')
    scripts = re.findall(r'<script\b[^>]*>(.*?)</script>', main.DASHBOARD_HTML, re.S)
    for source in scripts:
        result = subprocess.run([node, '--check'], input=source, text=True, encoding='utf-8', capture_output=True)
        assert result.returncode == 0, result.stderr


def _tool_call_history_messages(prefix: str):
    id1 = f'{prefix}_call_1_{uuid.uuid4().hex[:8]}'
    id2a = f'{prefix}_call_2a_{uuid.uuid4().hex[:8]}'
    id2b = f'{prefix}_call_2b_{uuid.uuid4().hex[:8]}'
    return [
        OpenAIMessage(role='user', content='start'),
        OpenAIMessage(
            role='assistant',
            content=None,
            tool_calls=[{'id': id1, 'type': 'function', 'function': {'name': 'tool_a', 'arguments': '{}'}}],
        ),
        OpenAIMessage(role='tool', tool_call_id=id1, name='tool_a', content='{"ok": 1}'),
        OpenAIMessage(
            role='assistant',
            content=None,
            tool_calls=[
                {'id': id2a, 'type': 'function', 'function': {'name': 'tool_b', 'arguments': '{}'}},
                {'id': id2b, 'type': 'function', 'function': {'name': 'tool_c', 'arguments': '{}'}},
            ],
        ),
        OpenAIMessage(role='tool', tool_call_id=id2a, name='tool_b', content='{"ok": 2}'),
        OpenAIMessage(role='tool', tool_call_id=id2b, name='tool_c', content='{"ok": 3}'),
        OpenAIMessage(role='user', content='continue'),
    ]


def test_missing_signature_warning_is_aggregated_and_deduplicated_per_request(capsys):
    msgs = _tool_call_history_messages('express')
    contents = create_gemini_prompt(msgs, model_name='gemini-4-carbon')
    model_turns = [c for c in contents if c.role == 'model']
    assert len(model_turns) == 2
    assert model_turns[0].parts[0].thought_signature == SKIP_VALIDATOR_SENTINEL
    assert model_turns[1].parts[0].thought_signature == SKIP_VALIDATOR_SENTINEL
    assert model_turns[1].parts[1].thought_signature is None

    lines = [line for line in capsys.readouterr().out.splitlines() if '跳过校验哨兵' in line]
    assert len(lines) == 1
    assert '2 处历史工具调用' in lines[0]

    req = OpenAIRequest(model='gemini-4-carbon', messages=_tool_call_history_messages('dedupe'))
    create_gemini_prompt(req.messages, model_name='gemini-4-carbon', warn_dedupe_target=req)
    create_gemini_prompt(req.messages, model_name='gemini-4-carbon', warn_dedupe_target=req)
    lines = [line for line in capsys.readouterr().out.splitlines() if '跳过校验哨兵' in line]
    assert len(lines) == 1
    assert '_missing_thought_sig_warned' not in req.model_dump()
    assert '_missing_thought_sig_warned' not in (req.model_extra or {})

    fresh_req = OpenAIRequest(model='gemini-4-carbon', messages=_tool_call_history_messages('fresh'))
    create_gemini_prompt(fresh_req.messages, model_name='gemini-4-carbon', warn_dedupe_target=fresh_req)
    lines = [line for line in capsys.readouterr().out.splitlines() if '跳过校验哨兵' in line]
    assert len(lines) == 1


def test_cookie_proxy_aggregates_and_deduplicates_missing_signature_warning(capsys):
    req = OpenAIRequest(model='gemini-4-carbon', messages=_tool_call_history_messages('cookie'))
    body1 = cookie_proxy._build_batch_graphql_body('proj', 'gemini-4-carbon', req)
    body2 = cookie_proxy._build_batch_graphql_body('proj', 'gemini-4-carbon', req)
    assert body1['variables']['contents'] == body2['variables']['contents']

    lines = [line for line in capsys.readouterr().out.splitlines() if '跳过校验哨兵' in line]
    assert len(lines) == 1
    assert '2 处历史工具调用' in lines[0]


def test_resolve_tool_call_signature_standalone_warning_flag(capsys):
    _, sig1 = resolve_tool_call_signature(f'standalone_{uuid.uuid4().hex[:8]}', require_signature=True)
    assert sig1 == SKIP_VALIDATOR_SENTINEL
    lines = [line for line in capsys.readouterr().out.splitlines() if '跳过校验哨兵' in line]
    assert len(lines) == 1

    _, sig2 = resolve_tool_call_signature(
        f'silent_{uuid.uuid4().hex[:8]}',
        require_signature=True,
        emit_warning=False,
    )
    assert sig2 == SKIP_VALIDATOR_SENTINEL
    assert capsys.readouterr().out == ''
