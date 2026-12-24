#!/usr/bin/env python3
"""The one-time 720p default: fills a gap, never replaces a choice."""
import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "system_files/usr/libexec/odin/default-resolution"
loader = importlib.machinery.SourceFileLoader("default_resolution", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
d = importlib.util.module_from_spec(spec)
loader.exec_module(d)

KEY = '\t\t"GameResolutionGlobal"\t\t"%s"\n'


def config(section):
    return ('"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"GameResolutionGlobal"\t\t"decoy"\n\t}\n'
            + section + '}\n')


def gamescope(body):
    return config('\t"Gamescope"\n\t{\n\t\t"DisableFrameLimit"\n\t\t{\n\t\t\t"1"\t\t"1"\n\t\t}\n' + body + '\t}\n')


class Default(unittest.TestCase):
    def test_fills_a_missing_value(self):
        self.assertEqual(d.with_default(gamescope("")), gamescope(KEY % "1280x720"))

    def test_replaces_steams_default(self):
        self.assertEqual(d.with_default(gamescope(KEY % "Default")), gamescope(KEY % "1280x720"))

    def test_keeps_a_choice(self):
        for choice in ("Native", "1920x1080", "1280x800"):
            text = gamescope(KEY % choice)
            self.assertEqual(d.with_default(text), text)

    def test_adds_a_missing_section(self):
        self.assertEqual(d.with_default(config("")),
                         config('\t"Gamescope"\n\t{\n' + KEY % "1280x720" + '\t}\n'))

    def test_leaves_damaged_files_alone(self):
        for text in ("", "junk", '"UserLocalConfigStore"\n', gamescope("")[:-3], '"Other"\n{\n}\n'):
            self.assertIsNone(d.with_default(text))

    def run_main(self, home, model=b"ayn,odin2\0qcom,sm8550\0"):
        compatible = home / "compatible"
        compatible.write_bytes(model)
        d.COMPATIBLE = compatible
        d.pathlib.Path.home = classmethod(lambda cls: home)
        d.main()

    def test_runs_once_per_user_on_the_odin_2_only(self):
        real_home = d.pathlib.Path.home
        self.addCleanup(setattr, d.pathlib.Path, "home", real_home)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            path = home / ".local/share/Steam/userdata/42/config/localconfig.vdf"
            path.parent.mkdir(parents=True)
            path.write_text(gamescope(""))
            path.chmod(0o600)
            self.run_main(home, b"ayn,odin2portal\0qcom,sm8550\0")
            self.assertEqual(path.read_text(), gamescope(""))
            self.run_main(home)
            self.assertEqual(path.read_text(), gamescope(KEY % "1280x720"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text(gamescope(KEY % "Default"))
            self.run_main(home)
            self.assertEqual(path.read_text(), gamescope(KEY % "Default"))


if __name__ == "__main__":
    unittest.main()
