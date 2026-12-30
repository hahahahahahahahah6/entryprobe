from __future__ import annotations

import json
import subprocess
import zipfile

import pytest

from entryprobe.checker import (check_entry_points, direct_import_roots, ENTRY_OK,
    ENTRY_MISSING_ATTR, ENTRY_UNPARSEABLE, UNKNOWN_IMPORT, has_problems)
from entryprobe.cli import main
from entryprobe.installed import installed_source_context
from entryprobe.smoke import run_smoke, SmokeError
from entryprobe.wheel import (dist_name, module_present, parse_entry_points,
    parse_all_entry_points, read_wheel_metadata)


def check(src, files=None, sources=None, target='app:main'):
    data = {target.split(':')[0]: src}
    data.update(sources or {})
    return check_entry_points({'run': target}, files or ['app.py'], read_source=data.get)[0]


def test_attributes_and_syntax():
    assert check('def other(): pass').verdict == ENTRY_MISSING_ATTR
    assert has_problems([check('def other(): pass')])
    for src in ['async def main(): pass', 'class main: pass', '(main, x) = (1, 2)',
                'main: int', 'main += 1', 'import os as main', 'from x import y as main',
                'if True:\n main = 1', 'class X:\n main = 1',
                'def __getattr__(name): pass', 'from x import *']:
        assert check(src, files=['app.py', 'x.py']).verdict == ENTRY_OK
    assert check('def f():\n main = 1').verdict == ENTRY_MISSING_ATTR
    assert check('obj = 1', target='app:obj.method').verdict == ENTRY_OK
    assert check('', target='app').verdict == ENTRY_OK
    assert check('def broken(:').verdict == ENTRY_UNPARSEABLE
    assert direct_import_roots('def broken(:', 'app') == []


def test_dotted_and_relative_imports():
    files = ['app.py', 'pkg/__init__.py', 'pkg/sub.py']
    sources = {'pkg': 'exported = 1'}
    for statement, missing in [('import pkg.missing_sub', 'pkg.missing_sub'),
                               ('from pkg import missing_sub', 'pkg.missing_sub'),
                               ('from pkg.missing import thing', 'pkg.missing'),
                               ('import absent.deep', 'absent.deep')]:
        result = check(statement + '\ndef main(): pass', files, sources)
        assert result.verdict == UNKNOWN_IMPORT and missing in result.detail
    assert check('from pkg import sub, exported\ndef main(): pass', files, sources).verdict == ENTRY_OK
    assert check('from pkg import unknown\ndef main(): pass', files).verdict == ENTRY_OK
    result = check('from ..sibling import x\ndef main(): pass',
                   ['a/b/mod.py', 'a/__init__.py'], target='a.b.mod:main')
    assert 'a.sibling' in result.detail
    result = check('from . import sibling\ndef main(): pass', ['pkg/mod.py', 'pkg/__init__.py'],
                   {'pkg.mod': 'from . import sibling\ndef main(): pass', 'pkg': ''}, 'pkg.mod:main')
    assert 'pkg.sibling' in result.detail
    assert direct_import_roots('from ...outside import x', 'a.b.mod') == []


def test_guards_and_compound_blocks():
    src = '''if TYPE_CHECKING:
 import hidden
else:
 import visible
if not typing.TYPE_CHECKING:
 import active
else:
 import hidden2
if __name__ != '__main__':
 import live
else:
 import hidden3
with context:
 import inside_with
for x in []:
 import inside_for
while False:
 import inside_while
class C:
 import inside_class
 def method(self):
  import hidden4
'''
    assert direct_import_roots(src, 'app') == ['visible', 'active', 'live', 'inside_with', 'inside_for', 'inside_while', 'inside_class']


def test_entry_point_parsing_and_paths():
    text = '\ufeff[console_scripts]\nMyCLI = a:one%two\nMyCLI = a:main\n# hi\n\n[gui_scripts]\nGui = b:main\n'
    assert parse_entry_points(text) == {'MyCLI': 'a:main'}
    assert parse_all_entry_points(text)['gui_scripts'] == {'Gui': 'b:main'}
    for path, module in [('./mod.so', 'mod'), ('mod.cpython-312-x86_64-linux-gnu.so', 'mod'),
                         ('mod.pyd', 'mod'), ('pkg\\sub.abi3.so', 'pkg.sub'),
                         ('pkg/sub.py', 'pkg'), ('mod.pyc', 'mod')]:
        assert module_present([path], module)
    assert not module_present(['__pycache__/mod.pyc'], 'mod')
    assert not module_present(['Mod.py'], 'mod')
    assert dist_name('  ') == ''


def test_metadata_and_cli(tmp_path, capsys, monkeypatch):
    wheel = tmp_path / 'demo.whl'
    with zipfile.ZipFile(wheel, 'w') as z:
        z.writestr('demo.dist-info/METADATA', 'requires-dist: Example\n >=1\n')
        z.writestr('demo.dist-info/entry_points.txt', '[gui_scripts]\nGui=app:main\n')
        z.writestr('app.py', 'def main(): pass\n')
    assert read_wheel_metadata(str(wheel))['requires_dist'] == ['Example']
    assert main(['check', '--wheel', str(wheel), '--format', 'json']) == 0
    assert json.loads(capsys.readouterr().out)[0]['group'] == 'gui_scripts'
    monkeypatch.setattr('entryprobe.cli.run_smoke', lambda *a, **k: pytest.fail('must not run'))
    assert main(['smoke', '--wheel', str(wheel), '--entry', '../../evil']) == 2
    wheel.write_text('bad')
    assert main(['smoke', '--wheel', str(wheel)]) == 2
    assert 'Traceback' not in capsys.readouterr().err


def test_installed_sources_and_smoke_errors(tmp_path, monkeypatch):
    (tmp_path / 'app.py').write_text('def main(): pass')
    class Dist:
        files = ['app.py', '../outside.py']
        def locate_file(self, name): return tmp_path / name
        def read_text(self, name): return 'app\n'
    monkeypatch.setattr('entryprobe.installed.distribution', lambda name: Dist())
    reader, top = installed_source_context('demo')
    assert reader('app') == 'def main(): pass' and top == ['app']
    assert reader('outside') is None
    wheel = tmp_path / 'a.whl'
    wheel.write_text('x')
    with pytest.raises(SmokeError): run_smoke(str(wheel), '../bad', [])
    def timeout(*args, **kwargs):
        assert kwargs['errors'] == 'replace'
        raise subprocess.TimeoutExpired(args[0], 1)
    monkeypatch.setattr(subprocess, 'run', timeout)
    with pytest.raises(SmokeError, match='timed out'): run_smoke(str(wheel), 'ok', [])
