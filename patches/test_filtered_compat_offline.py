"""Offline regression tests; run with python -m unittest patches/test_filtered_compat_offline.py."""
import ast
import asyncio
import contextvars
import importlib
import pathlib
import runpy
import tempfile
import types
import unittest
import uuid
import zipfile
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
WHEEL = ROOT / 'patches/cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl'
MODULE = 'cognee_community_hybrid_adapter_falkor.falkor_adapter'


def patched_source(path):
    with zipfile.ZipFile(WHEEL) as wheel:
        path.write_bytes(wheel.read(MODULE.replace('.', '/') + '.py'))
    original = importlib.import_module
    def fake(name, package=None):
        return types.SimpleNamespace(__file__=str(path)) if name == MODULE else original(name, package)
    with patch('importlib.import_module', fake):
        runpy.run_path(str(ROOT / 'patches/patch_adapter.py'), run_name='__main__')
        first = path.read_bytes()
        runpy.run_path(str(ROOT / 'patches/patch_adapter.py'), run_name='__main__')
        assert first == path.read_bytes()
    return first.decode()


def methods(source, names):
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'FalkorDBAdapter')
    chosen = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert len(chosen) == len(names)
    module = ast.Module(body=[ast.ClassDef(name='Adapter', bases=[], keywords=[], body=chosen, decorator_list=[])], type_ignores=[])
    namespace = {'asyncio': asyncio, 'UUID': uuid.UUID}
    exec(compile(ast.fix_missing_locations(module), '<real patched methods>', 'exec'), namespace)
    return namespace['Adapter']


class Rows(list):
    @property
    def result_set(self): return self


class Regression(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        source = patched_source(pathlib.Path(self.tmp.name) / 'adapter.py')
        self.adapter = methods(source, {'get_filtered_graph_data', '_filtered_graph_unfiltered'})()
        self.calls = []
        async def query(q, params=None):
            self.calls.append((q, params))
            return Rows([('x', 'y', 'LINK', {})] if '-[r]->' in q else [('a', {'type': 'FactConflict', 'resolution_source': 'user', 'selected_fact': 'yes', 'dataset_id': 'd'})])
        async def full():
            self.calls.append(('FULL', None))
            return [('full', {})], [('x', 'y', 'LINK', {})]
        self.adapter.query = query
        self.adapter.get_graph_data = full

    async def test_filtered_and_default(self):
        uid = uuid.uuid4()
        nodes, edges = await self.adapter.get_filtered_graph_data([{'type': ['FactConflict'], 'id': [uid]}, {'empty': []}], include_edges=False)
        self.assertEqual(edges, [])
        self.assertEqual(nodes[0][0], 'a')
        self.assertEqual(len(self.calls), 1)
        q, p = self.calls[0]
        self.assertIn('n.type IN $values_0_type AND n.id IN $values_0_id', q)
        self.assertEqual(p, {'values_0_type': ['FactConflict'], 'values_0_id': [str(uid)]})
        self.calls.clear()
        _, edges = await self.adapter.get_filtered_graph_data([{'type': ['FactConflict']}])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(edges), 1)
        self.assertTrue(any('m.type IN $values_0_type' in q for q, _ in self.calls))

    async def test_empty_filters_do_not_read_edges(self):
        for filters in ([], [{'type': []}]):
            self.calls.clear()
            nodes, edges = await self.adapter.get_filtered_graph_data(filters, include_edges=False)
            self.assertEqual((nodes[0][0], edges), ('a', []))
            self.assertEqual(len(self.calls), 1)
            self.assertNotIn('-[r]->', self.calls[0][0])
            self.calls.clear()
            _, edges = await self.adapter.get_filtered_graph_data(filters)
            self.assertEqual(self.calls[0][0], 'FULL')
            self.assertEqual(len(edges), 1)

    async def test_actual_resolution_reader(self):
        source = (ROOT / 'cognee/modules/retrieval/utils/resolved_context.py').read_text()
        tree = ast.parse(source)
        func = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_read_user_resolutions')
        ns = {'current_dataset_id': contextvars.ContextVar('dataset', default='d'), 'read_list_property': lambda props, name: props.get(name, [])}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[func], type_ignores=[])), '<actual resolution reader>', 'exec'), ns)
        rows = await ns['_read_user_resolutions'](self.adapter)
        self.assertEqual(rows[0]['selected_fact'], 'yes')
        self.assertEqual(len(self.calls), 1)
        self.assertIn('n.type IN $values_0_type', self.calls[0][0])
        ns['current_dataset_id'].set('other')
        self.assertEqual(await ns['_read_user_resolutions'](self.adapter), [])

if __name__ == '__main__': unittest.main()
