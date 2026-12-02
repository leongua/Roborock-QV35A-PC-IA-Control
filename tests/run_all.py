"""Esegue tutte le prove offline: nessuna usa il robot o la rete esterna."""
import pathlib
import subprocess
import sys

here = pathlib.Path(__file__).resolve().parent
failed = []
for test in sorted(here.glob("test_*.py")):
    result = subprocess.run([sys.executable, str(test)], capture_output=True, text=True, encoding="utf-8")
    ok = result.returncode == 0 and "TUTTO OK" in result.stdout
    print(("ok      " if ok else "FALLITO ") + test.name)
    if not ok:
        failed.append(test.name)
        print(result.stdout[-800:], result.stderr[-800:])
sys.exit(1 if failed else 0)
