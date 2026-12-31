"""Smoke test the installed wheel with python -I, without a game or display."""
from importlib.metadata import distribution
import os
from pathlib import Path
import sys
import sysconfig

import numpy as np
from ok import _native


dist = distribution("ok-script")
assert dist.version == os.environ["OK_SCRIPT_BUILD_VERSION"]
assert dist.files
tools = {"benchmarks", "diagnostics", "examples", "tests"}
unexpected = [str(path) for path in dist.files if path.parts[0] in tools]
assert not unexpected, f"Repository tools shipped as packages: {unexpected}"
root = Path(_native.__file__).resolve().parent
assert root.is_relative_to(Path(sys.prefix).resolve()), root
assert (root / "agent_resources/.agents/skills/setup-env/SKILL.md").is_file()
assert (root / "agent_resources/examples/mcp_observe.py").is_file()
if sys.platform == "win32":
    native = _native.native
    assert native is not None, "Native extension failed to import"
    expected = root / "_bin" / ("ok_script_native" + sysconfig.get_config_var("EXT_SUFFIX"))
    assert Path(native.__file__).samefile(expected)
    assert native.WGCSession and native.BitBltSession and native.DesktopDuplication
    pixels = np.zeros((8, 32, 3), dtype=np.uint8)
    pixels[1, 2] = (3, 4, 5)
    assert _native.count_color(pixels, (3, 4, 5), (3, 4, 5)) == 1
    scores = np.array([[0, 1, 0]], dtype=np.float32)
    assert _native.filter_matches(scores, 0.5, 1, 1) == [((1, 0), 1.0)]
    print("Loaded", native.__file__)
else:
    assert _native.native is None
    assert not list(root.rglob("*.pyd"))
    print("Verified portable fallback", root)
