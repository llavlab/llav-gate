"""Minimal test runner (no pytest in the MLX venv): runs every test_* function in tests/test_*.py."""
import importlib.util, sys, traceback
from pathlib import Path
fails = 0; n = 0
for f in sorted(Path(__file__).parent.glob("test_*.py")):
    spec = importlib.util.spec_from_file_location(f.stem, f); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    for name in dir(m):
        if name.startswith("test_"):
            n += 1
            try: getattr(m, name)()
            except Exception: fails += 1; print("FAIL", f.name, name); traceback.print_exc(limit=3)
print(f"{n - fails}/{n} passed"); sys.exit(1 if fails else 0)
