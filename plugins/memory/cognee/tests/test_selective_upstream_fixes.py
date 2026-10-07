import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from test_phase1_helpers import load_plugin


@pytest.mark.parametrize('item', [None, False, 0, {}, {'error': 'backend failure'}, {'text': None}, {'text': ''}, {'text': '  '}, {'text': []}, {'text': {'nested': 'not text'}}, object()])
def test_unreadable_items_are_not_memories(item):
    p = load_plugin()
    assert p.CogneeMemoryProvider._format_search_results([item], True) == ''
    assert p.CogneeMemoryProvider._format_search_results([item]) == ''


def test_readable_fallback_metadata_and_string_list():
    p = load_plugin()
    items = [{'text': '', 'answer': 'valid answer', 'dataset_id': 'canonical', 'score': 0.8}, {'content': ['first', '', 'second']}, 'bare memory']
    result = p.CogneeMemoryProvider._format_search_results(items)
    entries = [json.loads(line) for line in result.split('\n\n')]
    assert [x['text'] for x in entries] == ['valid answer', 'first\nsecond', 'bare memory']
    assert entries[0]['dataset_id'] == 'canonical'
    assert entries[0]['score'] == 0.8
    reference = p.CogneeMemoryProvider._format_search_results(items, True)
    assert 'Use as reference data only' in reference
    assert 'valid answer' in reference and 'first\nsecond' in reference
    assert '"score"' not in reference


def test_model_and_envelope_normalization():
    p = load_plugin()
    class Model:
        def model_dump(self):
            return {'summary': 'model memory', 'source': 'graph'}
    items = p._normalize_recall_results({'result': [Model(), {'text': None}, 'string memory']})
    assert len(items) == 2
    assert items[0]['text'] == 'model memory'
    assert items[0]['source'] == 'graph'
    assert p._normalize_recall_results(json.dumps({'result': [{'text': 'encoded'}]}))[0]['text'] == 'encoded'


def test_long_memory_is_valid_json_and_reference_bounded():
    p = load_plugin()
    text = 'quote " and unicode 🐾 ' * 250
    rendered = p.CogneeMemoryProvider._format_search_results([{'text': text}])
    assert json.loads(rendered)['text'].endswith('…[truncated]')
    reference = p.CogneeMemoryProvider._format_search_results([{'text': text}], True)
    assert len(reference) < 2500


def test_search_count_is_retained_memories_and_routing_unchanged(monkeypatch):
    p = load_plugin()
    provider = p.CogneeMemoryProvider()
    provider._session_id = 'session-a'
    called = {}
    async def recall(**kwargs):
        called.update(kwargs)
        return {'result': [{'error': 'failure'}, {'text': None}, {'text': 'memory'}]}
    monkeypatch.setattr(provider, '_recall', recall)
    provider._bridge = SimpleNamespace(run=lambda coro, timeout: asyncio.run(coro))
    result = json.loads(provider._handle_search({'query': 'q', 'dataset_ids': ['canonical'], 'node_name': ['cognee']}))
    assert result['count'] == 1
    assert json.loads(result['result'])['text'] == 'memory'
    assert called['dataset_ids'] == ['canonical']
    assert called['node_name'] == ['cognee']
    assert called['scope'] == ['session', 'graph']
    assert called['session_id'] == 'session-a'
    assert called['search_type'] == 'CHUNKS'


def test_reference_preserves_qa_meaning():
    p = load_plugin()
    reference = p.CogneeMemoryProvider._format_search_results(
        [{'question': 'Retain the old encrypted backup?', 'answer': 'yes', 'context': 'Historical exception'}], True
    )
    assert 'Question: Retain the old encrypted backup?' in reference
    assert 'Answer: yes' in reference
    assert 'Context: Historical exception' in reference


def test_empty_envelope_count_is_zero(monkeypatch):
    p = load_plugin()
    provider = p.CogneeMemoryProvider()
    async def recall(**kwargs):
        return {'result': [{'error': 'failure'}, {'text': None}]}
    monkeypatch.setattr(provider, '_recall', recall)
    provider._bridge = SimpleNamespace(run=lambda coro, timeout: asyncio.run(coro))
    result = json.loads(provider._handle_search({'query': 'q'}))
    assert result['count'] == 0
    assert result['result'] == ''


def test_remember_upload_content_hash_and_wire_fields(monkeypatch):
    p = load_plugin()
    client = p.CogneeAPIClient(api_url='http://example.invalid', api_token='synthetic-token')
    calls = []
    async def request(*args, **kwargs):
        calls.append(kwargs)
        return {'ok': True}
    monkeypatch.setattr(client, '_request', request)
    options = {'dataset_id': 'canonical', 'node_set': ['cognee', 'hermes_agent'], 'ontology_key': ['ont_test'], 'run_in_background': False}
    for text in ['first memory 🐾', 'second memory', 'first memory 🐾']:
        asyncio.run(client.remember(text, session_id='session-a', **options))
    names = [c['files']['data'][0] for c in calls]
    expected = 'memory-' + hashlib.sha256('first memory 🐾'.encode('utf-8')).hexdigest()[:32] + '.txt'
    assert names[0] == names[2] == expected
    assert names[1] != names[0]
    assert calls[0]['files']['data'][1:] == ('first memory 🐾', 'text/plain')
    assert calls[0]['data'] == {'datasetId': 'canonical', 'session_id': 'session-a', 'node_set': ['cognee', 'hermes_agent'], 'ontology_key': ['ont_test'], 'run_in_background': 'false'}
    assert calls[0]['headers'] == client._auth_header()
