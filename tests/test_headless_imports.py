import ast
import os
import subprocess
import sys
import unittest
from importlib.util import resolve_name
from pathlib import Path


class TestHeadlessImports(unittest.TestCase):
    def test_runtime_does_not_import_test_or_benchmark_code(self):
        # Check lazy imports inside functions too. ok.test is a public helper
        # for downstream tests, so only its own modules may depend on it.
        root = Path(__file__).resolve().parents[1]
        forbidden = {'tests', 'benchmarks', 'diagnostics', 'examples', 'ok.agent_resources.examples', 'ok.test', 'pytest'}
        forbidden.update(p.stem for p in (root / 'benchmarks').glob('child_session_*.py'))
        prefixes = tuple(f'{name}.' for name in forbidden)
        violations = []
        for path in (root / 'ok').rglob('*.py'):
            relative = path.relative_to(root)
            if relative.parts[1] == 'test':
                continue
            package = '.'.join(relative.parent.parts)
            for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    module = resolve_name('.' * node.level + (node.module or ''), package)
                    names = [f'{module}.{alias.name}' for alias in node.names]
                else:
                    continue
                for name in names:
                    if name in forbidden or name.startswith(prefixes):
                        violations.append(f'{relative}:{node.lineno} imports {name}')
        self.assertEqual([], violations)

    def test_core_imports_without_qt_packages(self):
        source = (
            "import sys; "
            "sys.modules['PySide6'] = None; "
            "sys.modules['qfluentwidgets'] = None; "
            "sys.modules['packaging'] = None; "
            "sys.modules['mcp'] = None; "
            "import ok; "
            "from ok import Icon; "
            "from ok.core.events import communicate; "
            "from ok.core.plugins import github_release_assets; "
            "from ok.task.task import BaseTask; "
            "from ok.task.TaskExecutor import TaskExecutor; "
            "from ok.util.GlobalConfig import basic_options"
        )
        result = subprocess.run(
            [sys.executable, "-c", source],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stderr)

    def test_semantic_icons_do_not_load_qt(self):
        source = (
            "import sys; "
            "sys.modules['PySide6'] = None; "
            "sys.modules['qfluentwidgets'] = None; "
            "from ok import ConfigOption, Icon; "
            "option = ConfigOption('Character Config', icon=Icon.PEOPLE); "
            "assert option.icon == 'people'"
        )
        result = subprocess.run(
            [sys.executable, "-c", source],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(0, result.returncode, result.stderr)

    def test_qt_ui_imports_without_fluent_widgets(self):
        # Every UI module must load with only PySide6 present.
        source = (
            "import sys, pkgutil, importlib; "
            "sys.modules['qfluentwidgets'] = None; "
            "sys.modules['qframelesswindow'] = None; "
            "import ok.ui.qt as qt; "
            "names = [m.name for m in pkgutil.walk_packages(qt.__path__, 'ok.ui.qt.')]; "
            "[importlib.import_module(name) for name in names]; "
            "print(len(names))"
        )
        result = subprocess.run(
            [sys.executable, "-c", source],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            capture_output=True,
            text=True,
            timeout=120,
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        )
        self.assertEqual(0, result.returncode, result.stderr[-3000:])
        self.assertGreater(int(result.stdout.strip().splitlines()[-1]), 40)


if __name__ == "__main__":
    unittest.main()
