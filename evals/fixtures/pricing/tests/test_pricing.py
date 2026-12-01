import importlib.util
from pathlib import Path


source = Path(__file__).resolve().parents[1] / "app" / "pricing.py"
spec = importlib.util.spec_from_file_location("pricing", source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_discount_is_subtracted():
    assert module.calculate_total(100, 15) == 85
