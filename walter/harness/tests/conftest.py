import importlib.util, sys
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[1]

def _load(name: str, directory: Path) -> None:
    if name in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(
        name, directory / "__init__.py", submodule_search_locations=[str(directory)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)

_load("web_harness", HARNESS / "web" / "app")
_load("spark_mcp", HARNESS / "mcp" / "spark_mcp")
