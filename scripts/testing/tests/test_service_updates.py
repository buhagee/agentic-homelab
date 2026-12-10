import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[3]


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


coverage = load(ROOT / "scripts/testing/check-service-updates.py")


class ServiceUpdateTests(unittest.TestCase):
    def test_future_image_cannot_borrow_an_unrelated_pin(self):
        pins = {"PIN": ("docker", "example/tool")}
        for image in ("example/tool:latest", "unrelated/tool:${PIN}"):
            with self.assertRaises(ValueError):
                coverage.check_images({"service": {"image": image}}, pins)
        coverage.check_images({"service": {"image": "example/tool:${PIN}"}}, pins)
