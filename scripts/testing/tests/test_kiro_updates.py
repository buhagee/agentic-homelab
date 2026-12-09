import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


publish = load(ROOT / "infrastructure/kiro-crew/publish.py")
native = load(ROOT / "infrastructure/kiro-crew/native.py")
coverage = load(ROOT / "scripts/testing/check-service-updates.py")


class Updates(unittest.TestCase):
    def test_pins_are_data(self):
        for bad in ("", "x", "0.1.0\nPIN=0.1.0", "0.1.0; false", "latest"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                publish.pin("PIN=" + bad, "PIN", publish.VERSION)
        self.assertEqual(publish.pin("X=1\nPIN=0.1.0", "PIN", publish.VERSION), "0.1.0")

    def test_stopped_ingress_stays_stopped(self):
        with patch.object(publish, "current", return_value=""), patch.object(publish, "compose") as run:
            publish.update_ingress("unused")
            run.assert_not_called()

    def test_failed_ingress_returns_to_previous_digest(self):
        old = "v1.1.0@sha256:" + "a" * 64
        new = "v1.2.0@sha256:" + "b" * 64
        with patch.object(publish, "current", return_value="fixture"), patch.object(
            publish, "inspect", return_value="envoyproxy/envoy:" + old
        ), patch.object(publish, "compose") as run, patch.object(
            publish, "check_ingress", side_effect=[RuntimeError("readiness"), None]
        ) as check, patch.object(publish.os.path, "lexists", return_value=False):
            with self.assertRaises(RuntimeError):
                publish.update_ingress(new)
            self.assertEqual([c.args[0:2] for c in run.call_args_list], [(new, "pull"), (new, "up"), (old, "up")])
            self.assertEqual([c.args[0] for c in check.call_args_list], [new, old])

    def test_trial_recovers_on_next_start_and_stays_deferred(self):
        with TemporaryDirectory() as tmp, patch.object(native, "STATE", Path(tmp) / "state"), patch.object(
            native, "desired", return_value="1.2.3"
        ), patch.object(native, "installed", return_value="1.2.2"), patch.object(native, "install") as install:
            native.save({"good": "1.2.2"})
            native.prepare()
            self.assertEqual(native.state()["trial"], "1.2.3")
            native.prepare()  # Even a crash before readiness triggers recovery.
            native.prepare()
            self.assertEqual([c.args[0] for c in install.call_args_list], ["1.2.3", "1.2.2"])
            self.assertEqual(native.state()["failed"], "1.2.3")

    def test_future_image_cannot_borrow_an_unrelated_pin(self):
        pins = {"PIN": ("docker", "example/tool")}
        for image in ("example/tool:latest", "unrelated/tool:${PIN}"):
            with self.assertRaises(ValueError):
                coverage.check_images({"service": {"image": image}}, pins)
        coverage.check_images({"service": {"image": "example/tool:${PIN}"}}, pins)
