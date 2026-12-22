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


# The packages of the use cases that publish events: Chat Dispatch, Fleet, Model Placement,
# Leasing and Health.
USE_CASE_PACKAGES = [
    "llm_home_lab.dispatch",
    "llm_home_lab.fleet",
    "llm_home_lab.placement",
    "llm_home_lab.leases",
    "llm_home_lab.health",
]

IMPORT_EACH_USE_CASE = """
import importlib
import json
import pkgutil
import sys

def observability_loaded():
    return {name for name in sys.modules if name.startswith("llm_home_lab.observability")}

pulled_in = {}
for package_name in json.loads(sys.argv[1]):
    before = observability_loaded()
    package = importlib.import_module(package_name)
    names = [package_name] + [
        info.name for info in pkgutil.walk_packages(package.__path__, package_name + ".")
    ]
    for name in names:
        importlib.import_module(name)
        after = observability_loaded()
        if after - before:
            pulled_in[name] = sorted(after - before)
        before = after
print(json.dumps(pulled_in))
"""


def test_no_use_case_loads_observability():
    # ADR 0035, domain events for observability: the use cases publish events, and metrics,
    # the completion log, the activity log and alerts subscribe to them.

    result = subprocess.run(
        [sys.executable, "-c", IMPORT_EACH_USE_CASE, json.dumps(USE_CASE_PACKAGES)],
        capture_output=True,
        text=True,
        check=True,
    )

    assert json.loads(result.stdout) == {}
