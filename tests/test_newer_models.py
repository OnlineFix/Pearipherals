"""Recognition and feedback for Apple models the maintainer cannot test."""

import ast
from pathlib import Path
import types
import unittest
from unittest import mock

import pearipherals_core as core


ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "pearipherals.py"
COMPATIBILITY_URL = (
    "https://github.com/OnlineFix/Pearipherals/issues/new"
    "?template=compatibility_report.yml"
)
KNOWN_GOOD = {0x0267, 0x0265}
NEWER_KEYBOARDS = {0x026C, 0x029A, 0x029C, 0x029F, 0x0320, 0x0321, 0x0322}
NEWER_TRACKPADS = {0x0324}


def battery_channel(product_id, path=None, vendor_id=0x004C, usage=0x14):
    return {"vendor_id": vendor_id, "product_id": product_id,
            "usage_page": 0xFF00, "usage": usage,
            "path": path or f"{product_id:04x}".encode()}


def report(percent, flags=0):
    return bytes((0x90, flags, percent))


class FakeBackend:
    def __init__(self, devices, reports=None):
        self.devices = devices
        self.reports = reports or {}
        self.queries = []

    def enumerate_devices(self):
        if isinstance(self.devices, Exception):
            raise self.devices
        return self.devices

    def request_report(self, path):
        self.queries.append(path)
        value = self.reports.get(path, OSError("asleep"))
        if isinstance(value, Exception):
            raise value
        return value


def poll(backend):
    return core.BatteryPoller(backend, lambda snapshot: None).poll_once()


def load_app(name, namespace):
    tree = ast.parse(APP_PATH.read_text(encoding="utf-8"), str(APP_PATH))
    node = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.Module([node], type_ignores=[]), str(APP_PATH), "exec"),
         namespace)
    return namespace[name]


class ModelTableTests(unittest.TestCase):
    def test_only_previously_supported_models_are_not_experimental(self):
        models = core.KEYBOARD_MODELS + core.TRACKPAD_MODELS

        self.assertEqual(
            KNOWN_GOOD, {m.product_id for m in models if not m.experimental}
        )
        self.assertEqual(
            NEWER_KEYBOARDS | NEWER_TRACKPADS,
            {m.product_id for m in models if m.experimental},
        )

    def test_known_good_model_is_first_and_every_label_is_unique(self):
        self.assertEqual(0x0267, core.KEYBOARD_MODELS[0].product_id)
        self.assertEqual(0x0265, core.TRACKPAD_MODELS[0].product_id)
        labels = [m.status_label
                  for m in core.KEYBOARD_MODELS + core.TRACKPAD_MODELS]
        self.assertEqual(len(labels), len(set(labels)))

    def test_status_label_marks_experimental_models(self):
        for model in core.KEYBOARD_MODELS + core.TRACKPAD_MODELS:
            with self.subTest(model=model.label):
                self.assertEqual(
                    model.experimental,
                    model.status_label.endswith(" - experimental"),
                )


class NewerTrackpadPathTests(unittest.TestCase):
    PATH = (r"\\?\HID#{{00001124-0000-1000-8000-00805f9b34fb}}"
            r"_VID&{vid}_PID&{pid}&Col01&Col01#a&2727b852&0&0000")

    def test_both_trackpad_generations_are_accepted_over_bluetooth(self):
        for pid in ("0265", "0324"):
            with self.subTest(pid=pid):
                self.assertTrue(core.is_target_trackpad_path(
                    self.PATH.format(vid="0001004c", pid=pid)))

    def test_other_products_and_transports_stay_excluded(self):
        for vid, pid in (
            ("0001004c", "0320"),   # an Apple keyboard is not a trackpad
            ("0001004c", "0323"),   # USB-C Magic Mouse
            ("000205ac", "0324"),   # not the Bluetooth vendor ID
            ("00011234", "0324"),   # another vendor reusing the number
        ):
            with self.subTest(vid=vid, pid=pid):
                self.assertFalse(core.is_target_trackpad_path(
                    self.PATH.format(vid=vid, pid=pid)))
        self.assertFalse(core.is_target_trackpad_path(None))


class NewerModelBatteryTests(unittest.TestCase):
    def test_every_newer_model_reports_its_battery(self):
        for pid in sorted(NEWER_KEYBOARDS | NEWER_TRACKPADS):
            with self.subTest(pid=hex(pid)):
                backend = FakeBackend([battery_channel(pid, b"p")],
                                      {b"p": report(64, 0x03)})

                snapshot, delay = poll(backend)

                field = "trackpad" if pid in NEWER_TRACKPADS else "keyboard"
                other = "keyboard" if field == "trackpad" else "trackpad"
                self.assertEqual(core.BatteryResult("available", 64, True, False),
                                 getattr(snapshot, field))
                model = getattr(snapshot, field + "_model")
                self.assertEqual(pid, model.product_id)
                self.assertTrue(model.experimental)
                self.assertEqual("not_detected", getattr(snapshot, other).status)
                self.assertIsNone(getattr(snapshot, other + "_model"))
                self.assertEqual(300.0, delay)

    def test_known_good_model_keeps_priority_when_both_are_connected(self):
        backend = FakeBackend(
            [battery_channel(0x0324), battery_channel(0x0265)],
            {b"0265": report(70), b"0324": report(10)},
        )

        snapshot, _ = poll(backend)

        self.assertEqual(70, snapshot.trackpad.percentage)
        self.assertEqual(0x0265, snapshot.trackpad_model.product_id)
        self.assertEqual([b"0265"], backend.queries)

    def test_a_readable_newer_model_wins_over_an_unreadable_older_one(self):
        backend = FakeBackend(
            [battery_channel(0x0267), battery_channel(0x0321)],
            {b"0321": report(55)},
        )

        snapshot, _ = poll(backend)

        self.assertEqual(55, snapshot.keyboard.percentage)
        self.assertEqual(0x0321, snapshot.keyboard_model.product_id)

    def test_model_is_named_even_when_its_battery_channel_is_absent(self):
        # This is the signal that tells us a customer's device was seen but
        # exposes its battery somewhere this version does not look.
        backend = FakeBackend([battery_channel(0x0324, usage=0x0B)])

        snapshot, _ = poll(backend)

        self.assertEqual("not_detected", snapshot.trackpad.status)
        self.assertEqual(0x0324, snapshot.trackpad_model.product_id)
        self.assertEqual([], backend.queries)

    def test_other_vendors_and_products_are_never_queried(self):
        backend = FakeBackend([
            battery_channel(0x0324, vendor_id=0x1234),
            battery_channel(0x0324, vendor_id=0x05AC),
            battery_channel(0x0323),
        ])

        snapshot, delay = poll(backend)

        self.assertEqual([], backend.queries)
        self.assertIsNone(snapshot.trackpad_model)
        self.assertIsNone(snapshot.keyboard_model)
        self.assertEqual(900.0, delay)

    def test_model_stays_known_while_the_device_sleeps(self):
        backend = FakeBackend([battery_channel(0x0320, b"k")],
                              {b"k": report(80)})
        poller = core.BatteryPoller(backend, lambda snapshot: None)
        poller.poll_once()

        for asleep in ([], OSError("enumeration failed")):
            with self.subTest(asleep=type(asleep).__name__):
                backend.devices = asleep
                snapshot, _ = poller.poll_once()
                self.assertEqual(0x0320, snapshot.keyboard_model.product_id)
                self.assertNotEqual("available", snapshot.keyboard.status)


class ModelSupportStateTests(unittest.TestCase):
    def test_model_state_is_a_fixed_label_or_not_seen(self):
        from pearipherals_support import SUPPORT_ENUMS, model_state

        self.assertEqual("not seen", model_state(None))
        for field, models in (("keyboard_model", core.KEYBOARD_MODELS),
                              ("trackpad_model", core.TRACKPAD_MODELS)):
            self.assertEqual(
                {"not seen"} | {model_state(m) for m in models},
                set(SUPPORT_ENUMS[field]),
            )

    def test_model_labels_never_contain_a_hardware_number(self):
        from pearipherals_support import SUPPORT_ENUMS

        for field in ("keyboard_model", "trackpad_model"):
            for label in SUPPORT_ENUMS[field]:
                with self.subTest(label=label):
                    self.assertNotRegex(label.lower(), r"0x|pid|vid|004c")


class ExperimentalFeedbackTests(unittest.TestCase):
    @staticmethod
    def _seen(**models):
        reading = core.BatteryResult("not_detected")
        snapshot = core.BatterySnapshot(reading, reading, 1.0, **models)
        return load_app("experimental_model_seen", {
            "battery_snapshots": types.SimpleNamespace(snapshot=lambda: snapshot),
        })()

    def test_feedback_entry_shows_only_for_experimental_models(self):
        self.assertFalse(self._seen())
        self.assertFalse(self._seen(keyboard_model=core.KEYBOARD_MODELS[0],
                                    trackpad_model=core.TRACKPAD_MODELS[0]))
        self.assertTrue(self._seen(keyboard_model=core.KEYBOARD_MODELS[-1]))
        self.assertTrue(self._seen(keyboard_model=core.KEYBOARD_MODELS[0],
                                   trackpad_model=core.TRACKPAD_MODELS[-1]))

    def test_feedback_opens_the_fixed_form_only_when_clicked(self):
        opened = []
        callback = load_app("on_report_compatibility", {
            "open_support_link": opened.append,
            "COMPATIBILITY_URL": COMPATIBILITY_URL,
        })
        self.assertEqual([], opened)

        callback(mock.Mock(), mock.Mock())

        self.assertEqual([COMPATIBILITY_URL], opened)

    def test_link_opener_accepts_the_form_but_not_an_extended_address(self):
        opened = []
        open_link = load_app("open_support_link", {
            "webbrowser": types.SimpleNamespace(open=opened.append),
            "append_error": lambda message: None,
            "DOCS_URL": "https://example.invalid/docs",
            "REPORT_URL": "https://example.invalid/issues",
            "COMPATIBILITY_URL": COMPATIBILITY_URL,
        })

        open_link(COMPATIBILITY_URL + "&device-model=anything")
        self.assertEqual([], opened)

        open_link(COMPATIBILITY_URL)
        self.assertEqual([COMPATIBILITY_URL], opened)

    def test_feedback_entry_is_wired_into_the_tray_menu(self):
        source = APP_PATH.read_text(encoding="utf-8")

        self.assertTrue(
            "on_report_compatibility,\n"
            "                visible=lambda item: experimental_model_seen())" in source,
            "missing tray entry for experimental model feedback",
        )


class NewerModelDocumentationTests(unittest.TestCase):
    def test_report_form_asks_for_the_model_lines_and_the_trackpad_driver(self):
        form = (ROOT / ".github" / "ISSUE_TEMPLATE" / "compatibility_report.yml"
                ).read_text(encoding="utf-8")

        self.assertIn("Keyboard model seen", form)
        self.assertIn("Trackpad model seen", form)
        self.assertIn("id: trackpad-driver", form)

    def test_public_pages_call_newer_models_experimental_and_untested(self):
        for page in ("README.md", "docs/index.html"):
            text = " ".join(
                (ROOT / page).read_text(encoding="utf-8").lower().split()
            )
            answer = text.split("are usb-c models, wired usb", 1)[1][:1400]
            with self.subTest(page=page):
                self.assertIn("experimental", answer)
                self.assertIn("not in the v1.2.1 download", answer)
                self.assertIn("has not been tested", answer)

    def test_privacy_policy_discloses_the_model_name(self):
        policy = (ROOT / "PRIVACY.md").read_text(encoding="utf-8").lower()

        self.assertTrue("apple model name" in policy, "model name not disclosed")


if __name__ == "__main__":
    unittest.main()
