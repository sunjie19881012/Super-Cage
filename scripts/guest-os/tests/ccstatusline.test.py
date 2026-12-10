import json
import os
from pathlib import Path
import re
import runpy
import shlex
import stat
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest


ASSETS = Path(__file__).resolve().parents[1]
configure = runpy.run_path(ASSETS / "configure-linux-ccstatusline.py")["configure"]
countdown = runpy.run_path(ASSETS / "ccstatusline-reset-time.py")["countdown"]
FOREGROUND = (46, 52, 64)
PALETTE = ((146, 187, 125), (110, 155, 207), (232, 164, 99),
           (169, 201, 149), (127, 168, 214), (237, 180, 122))
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class StatusLineTest(unittest.TestCase):
    def test_config_layout_and_existing_files(self):
        with TemporaryDirectory(prefix="cage statusline ") as temp:
            directory = Path(temp) / "config"
            config_path = configure(directory)
            helper = directory / "reset-time.py"
            config = json.loads(config_path.read_text())
            self.assertIn(r"\ue0b0", config_path.read_text())
            self.assertEqual(config["powerline"]["separators"], ["\ue0b0"])
            self.assertTrue(config["powerline"]["autoAlign"])
            self.assertEqual(config["colorLevel"], 3)
            self.assertEqual(config["defaultPadding"], " ")
            self.assertEqual(len(config["lines"]), 2)
            background_colors = []
            commands = []
            for line in config["lines"]:
                for widget in line:
                    self.assertEqual(widget["color"], "hex:2E3440")
                    background = widget["backgroundColor"].removeprefix("hex:")
                    if background not in background_colors:
                        background_colors.append(background)
                    if widget["type"] == "custom-command":
                        commands.append(shlex.split(widget["commandPath"]))
            self.assertEqual(background_colors, ["%02X%02X%02X" % rgb for rgb in PALETTE])
            self.assertEqual(commands, [["/usr/bin/python3", "-I", str(helper), window]
                                        for window in ("five_hour", "seven_day")])
            self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)
            config_path.write_text("custom settings")
            helper.write_text("custom helper")
            configure(directory)
            self.assertEqual(config_path.read_text(), "custom settings")
            self.assertEqual(helper.read_text(), "custom helper")

    def test_countdown_formats_and_missing_data(self):
        now = 1780000000
        window = "five_hour"
        for offset, expected in ((357001, "4d-3h·10m"), (11340, "3h·09m"),
                                 (2700, "45m"), (-120, "0m")):
            with self.subTest(offset=offset):
                payload = {"rate_limits": {window: {"resets_at": now + offset}}}
                self.assertEqual(countdown(payload, window, now), expected)
        for payload in ({}, {"rate_limits": None}, {"rate_limits": {window: {"resets_at": None}}}):
            self.assertEqual(countdown(payload, window, now), "")

    @unittest.skipUnless(os.environ.get("CAGE_CCSTATUSLINE_ENTRY"), "set CAGE_CCSTATUSLINE_ENTRY to the pinned renderer")
    def test_render_with_and_without_quota(self):
        entry = Path(os.environ["CAGE_CCSTATUSLINE_ENTRY"]).resolve()
        self.assertEqual(json.loads((entry.parents[1] / "package.json").read_text())["version"], "2.2.34")
        with TemporaryDirectory(prefix="cage statusline ") as temp:
            home = Path(temp)
            config = configure(home / ".config" / "ccstatusline")
            env = {"HOME": str(home), "PATH": os.environ["PATH"], "FORCE_COLOR": "3"}
            transcript = home / "session.jsonl"
            transcript.write_text(json.dumps({"type": "assistant", "message": {
                "id": "fixture-turn", "usage": {"input_tokens": 4600000, "output_tokens": 462000,
                                                 "cache_read_input_tokens": 13738000,
                                                 "cache_creation_input_tokens": 0},
            }}) + "\n", encoding="utf-8")
            payload = {
                "transcript_path": str(transcript),
                "model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
                "effort": {"level": "high"},
                "context_window": {"used_percentage": 42, "total_input_tokens": 18340000,
                                   "total_output_tokens": 460000, "current_usage": {
                                       "input_tokens": 100, "cache_read_input_tokens": 73100,
                                       "cache_creation_input_tokens": 26900, "output_tokens": 100,
                                   }},
            }
            now = time.time()
            with_quota = {**payload, "rate_limits": {
                "five_hour": {"used_percentage": 18.2, "resets_at": now + 3 * 3600 + 9 * 60 + 45},
                "seven_day": {"used_percentage": 14.1, "resets_at": now + 4 * 86400 + 3 * 3600 + 9 * 60 + 45},
            }}
            for data in (with_quota, payload):
                with self.subTest(quota="rate_limits" in data):
                    result = subprocess.run(["node", str(entry), "--config", str(config)],
                                            input=json.dumps(data), capture_output=True, text=True,
                                            encoding="utf-8", env=env, cwd=home, check=True, timeout=15)
                    colors = set(re.findall(r"\x1b\[(?:38|48);2;(\d+);(\d+);(\d+)m", result.stdout))
                    self.assertEqual({tuple(map(int, rgb)) for rgb in colors}, {*PALETTE, FOREGROUND})
                    lines = ANSI.sub("", result.stdout).replace("\xa0", " ").strip("\n").splitlines()
                    self.assertEqual(len(lines), 2, lines)
                    self.assertEqual([line.count("\ue0b0") for line in lines], [2, 2])
                    self.assertEqual([m.start() for m in re.finditer("\ue0b0", lines[0])],
                                     [m.start() for m in re.finditer("\ue0b0", lines[1])])
                    self.assertIn("Opus 5.5[high]", lines[0])
                    self.assertIn("Ctx: [42%]", lines[1])
                    self.assertIn("Total: 18.8M", lines[1])
                    self.assertIn("Cache Hit: 73.1%", lines[1])
                    if "rate_limits" in data:
                        self.assertIn("5h[82%] -> [3h·09m]", lines[0])
                        self.assertIn("7d[86%] -> [4d-3h·09m]", lines[0])
                    else:
                        self.assertRegex(lines[0], r"5h\[.*?\] -> \[\]")
                        self.assertRegex(lines[0], r"7d\[.*?\] -> \[\]")


if __name__ == "__main__":
    unittest.main()
