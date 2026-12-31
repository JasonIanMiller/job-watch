"""The scheduled task's template.

Parses tools/job_watch_task.xml; nothing here talks to Task Scheduler.
"""

import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
TOOLS = Path(__file__).resolve().parent.parent / "tools"
TEMPLATE = TOOLS / "job_watch_task.xml"
SCRIPT = TOOLS / "create_task.ps1"


class TaskDefinitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = ET.parse(TEMPLATE).getroot()

    def one(self, path):
        found = self.root.findall(path, NS)
        self.assertEqual(len(found), 1, path)
        return found[0]

    def text(self, path):
        return self.one(path).text

    def test_created_disabled(self):
        self.assertEqual(self.text("t:Settings/t:Enabled"), "false")

    def test_runs_as_you_only_when_signed_in_without_a_stored_password(self):
        self.assertEqual(self.text("t:Principals/t:Principal/t:LogonType"), "InteractiveToken")
        self.assertEqual(self.text("t:Principals/t:Principal/t:RunLevel"), "LeastPrivilege")
        self.assertEqual(self.text("t:Principals/t:Principal/t:UserId"), "{USER}")
        self.assertIsNone(self.root.find(".//t:Password", NS))

    def test_every_15_minutes_every_day(self):
        """The program holds back on days that aren't yours: see [window] days."""
        trigger = self.one("t:Triggers/t:CalendarTrigger")
        self.assertEqual(trigger.find("t:Repetition/t:Interval", NS).text, "PT15M")
        self.assertEqual(trigger.find("t:Repetition/t:Duration", NS).text, "P1D")
        self.assertEqual(trigger.find("t:ScheduleByDay/t:DaysInterval", NS).text, "1")

    def test_task_scheduler_never_encodes_run_times(self):
        """Run times, the window, and the summary time live in the sources file."""
        self.assertEqual(len(self.root.findall(".//t:CalendarTrigger", NS)), 1)
        times = re.findall(r"T(\d\d:\d\d:\d\d)", TEMPLATE.read_text(encoding="utf-8"))
        self.assertEqual(set(times), {"00:00:00"})       # the daily repetition's anchor

    def test_runs_missed_starts_once_and_never_overlaps(self):
        self.assertEqual(self.text("t:Settings/t:StartWhenAvailable"), "true")
        self.assertEqual(self.text("t:Settings/t:MultipleInstancesPolicy"), "IgnoreNew")

    def test_runs_unattended_on_a_desktop(self):
        self.assertEqual(self.text("t:Settings/t:DisallowStartIfOnBatteries"), "false")
        self.assertEqual(self.text("t:Settings/t:StopIfGoingOnBatteries"), "false")
        self.assertEqual(self.text("t:Settings/t:WakeToRun"), "false")

    def test_no_console_window(self):
        self.assertEqual(self.text("t:Actions/t:Exec/t:Command"), "{PYTHONW}")
        self.assertIn("pythonw.exe", SCRIPT.read_text(encoding="utf-8"))

    def test_the_command_is_a_live_run_in_the_program_folder(self):
        self.assertEqual(self.text("t:Actions/t:Exec/t:Arguments"),
                         "-B -m jobwatch run --live")
        self.assertEqual(self.text("t:Actions/t:Exec/t:WorkingDirectory"), "{BUILD}")

    def test_a_run_has_a_time_limit(self):
        self.assertRegex(self.text("t:Settings/t:ExecutionTimeLimit"), r"^PT\d+[HM]$")

    def test_one_action_only(self):
        self.assertEqual(len(self.root.findall("t:Actions/t:Exec", NS)), 1)


class CreationScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = SCRIPT.read_text(encoding="utf-8")

    def test_creates_only_with_the_create_switch(self):
        self.assertIn("[switch]$Create", self.script)
        self.assertRegex(self.script, r"if \(-not \$Create\)")

    def test_never_enables_or_starts_the_task(self):
        for banned in ("Enable-ScheduledTask", "Start-ScheduledTask", "schtasks"):
            self.assertNotIn(banned, self.script)

    def test_refuses_an_existing_task_and_checks_the_result_is_disabled(self):
        self.assertIn("already exists", self.script)
        self.assertIn("Disabled", self.script)

    def test_no_password_prompt_or_credential_handling(self):
        for banned in ("-Password", "Get-Credential", "ConvertTo-SecureString"):
            self.assertNotIn(banned, self.script)


if __name__ == "__main__":
    unittest.main()
