import builtins
from pathlib import Path
from types import SimpleNamespace
import sys

import numpy as np
import pytest


WORKER = Path(__file__).parents[2] / 'cloud' / 'worker.py'
LOADS = {'split': 'stems', 'analyse': 'beats', 'finish': 'onsets',
         'split_and_finish': 'stems onsets', 'render': 'stretch'}


@pytest.fixture
def worker_import(monkeypatch):
    def load(what=None, *, local=True, cuda=True, failure=None):
        events, registered = [], {}
        def record(name):
            events.append(name)
            if failure == name:
                raise RuntimeError('preload failed')
        def onset(name, **kwargs):
            assert kwargs['sr'] == 44100
            assert kwargs['y'].dtype == np.float32 and len(kwargs['y']) == 44100
            if name == 'strength':
                assert kwargs['hop_length'] == 64
            else:
                assert kwargs['hop_length'] == 256
                assert kwargs['units'] == 'samples' and kwargs['backtrack'] is True
            record(name)
        def zeros(size, *, device):
            assert size == 1 and device == 'cuda'
            record('cuda')
        modules = {
            'analysis': SimpleNamespace(_beat_tracker=lambda: record('beats')),
            'stages': SimpleNamespace(_get_model=lambda: record('stems')),
            'torch': SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: cuda), zeros=zeros),
            'librosa': SimpleNamespace(onset=SimpleNamespace(
                onset_strength=lambda **kw: onset('strength', **kw),
                onset_detect=lambda **kw: onset('detect', **kw))),
            'stretch': SimpleNamespace(),
        }
        class Image:
            @classmethod
            def debian_slim(cls, **kwargs):
                return cls()
            def __getattr__(self, name):
                return lambda *args, **kwargs: self
        def function(**options):
            def register(fn):
                events.append('register:' + fn.__name__)
                registered[fn.__name__] = options
                return SimpleNamespace(local=fn)
            return register
        modules['modal'] = SimpleNamespace(
            Image=Image, App=lambda *a, **kw: SimpleNamespace(function=function),
            Secret=SimpleNamespace(from_name=lambda name: None), is_local=lambda: local)
        for name, module in modules.items():
            monkeypatch.setitem(sys.modules, name, module)
        if what is None:
            monkeypatch.delenv('MYDJ_LOAD', raising=False)
        else:
            monkeypatch.setenv('MYDJ_LOAD', what)
        def importing(name, *args, **kwargs):
            if name == 'stretch':
                record('stretch')
            return builtins.__import__(name, *args, **kwargs)
        namespace = {'__file__': str(WORKER), '__name__': 'worker_startup_test',
                     '__builtins__': {**vars(builtins), '__import__': importing}}
        monkeypatch.setattr(sys, 'path', list(sys.path))
        exec(compile(WORKER.read_text(), str(WORKER), 'exec'), namespace)
        return namespace, events, registered
    return load


@pytest.mark.parametrize('what, expected', [
    ('', []), ('beats', ['beats']), ('stems', ['stems', 'cuda']),
    ('onsets', ['strength', 'detect']),
    ('stems onsets', ['stems', 'cuda', 'strength', 'detect']), ('stretch', ['stretch']),
])
def test_preload_loads_only_its_worker_dependencies(worker_import, what, expected):
    worker, events, _ = worker_import()
    events.clear()
    worker['_load'](what)
    assert events == expected


def test_stem_preload_does_not_initialize_cuda_without_a_gpu(worker_import):
    worker, events, _ = worker_import(cuda=False)
    events.clear()
    worker['_load']('stems')
    assert events == ['stems']


@pytest.mark.parametrize('name, what', LOADS.items())
def test_remote_startup_preloads_before_function_registration_and_wake(worker_import, name, what):
    worker, events, registered = worker_import(what, local=False)
    expected = {'stems': ['stems', 'cuda'], 'beats': ['beats'], 'onsets': ['strength', 'detect'],
                'stems onsets': ['stems', 'cuda', 'strength', 'detect'], 'stretch': ['stretch']}[what]
    assert events[:len(expected)] == expected
    assert all(event.startswith('register:') for event in events[len(expected):])
    assert {fn: options['env']['MYDJ_LOAD'] for fn, options in registered.items()} == LOADS
    args = {'analyse': ('', '', None), 'split_and_finish': ('', '', {}, None), 'render': ('', 0, 1, [])}
    if name in args:
        before = list(events)
        assert worker[name].local(*args[name]) == {}
        assert events == before


@pytest.mark.parametrize('local, what', [(True, 'stems onsets'), (False, None)])
def test_local_import_or_missing_selection_skips_model_loading(worker_import, local, what):
    _, events, _ = worker_import(what, local=local)
    assert events and all(event.startswith('register:') for event in events)


@pytest.mark.parametrize('what, failure', [('beats', 'beats'), ('stems', 'stems'), ('onsets', 'strength'), ('stretch', 'stretch')])
def test_preload_failure_prevents_remote_function_registration(worker_import, what, failure):
    with pytest.raises(RuntimeError, match='preload failed'):
        worker_import(what, local=False, failure=failure)
