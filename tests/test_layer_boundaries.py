import json
import subprocess
import sys

# Runs in a fresh interpreter because pytest has already loaded `llm_home_lab.api`. Checking
# what an import loads, not what a file says, also catches a dependency reached indirectly.
IMPORT_EVERYTHING_BELOW_HTTP = """
import importlib
import json
import pkgutil
import sys

import llm_home_lab

pulled_in = {}
for info in pkgutil.walk_packages(llm_home_lab.__path__, "llm_home_lab."):
    if info.name == "llm_home_lab.main" or info.name.startswith("llm_home_lab.api"):
        continue
    before = {name for name in sys.modules if name.startswith("llm_home_lab.api")}
    importlib.import_module(info.name)
    after = {name for name in sys.modules if name.startswith("llm_home_lab.api")}
    if after - before:
        pulled_in[info.name] = sorted(after - before)
print(json.dumps(pulled_in))
"""


def test_no_module_below_the_http_layer_loads_it():
    # ADR 0035: only `llm_home_lab.api` itself and `llm_home_lab.main` may depend on the HTTP
    # layer; the chat request model lives in `llm_home_lab.chat` for everything else.

    result = subprocess.run(
        [sys.executable, "-c", IMPORT_EVERYTHING_BELOW_HTTP],
        capture_output=True,
        text=True,
        check=True,
    )

    assert json.loads(result.stdout) == {}
