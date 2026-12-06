import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_tasks import lt
import lt_task_records as records


# Synthetic PowerShell command covering an absolute path and an account-relative path.
G1_SUPERVISOR_SCRIPT = (
    r"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $env:PYTHONIOENCODING='utf-8'; "
    r"$env:LT_HOME='C:\Example Tasks\test-home'; "
    r'python "$HOME\lt15-test\lt.py" supervise --task demo-notes'
)


class CommandPrefixTest(unittest.TestCase):
    command = "lt task start --id fixture --goal '测试前缀'"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lt16-prefix-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "工作区 ; 路径"
        self.workspace.mkdir()

    def matches(self, script, shell="pwsh.exe", workspace=None):
        return records._registration_args(
            [shell, "-c", script], "task", {"id": "fixture", "goal": "测试前缀"},
            str(workspace or self.workspace), lt,
        )

    def test_supervisor_command_with_powershell_prefix(self):
        with patch.object(records, "_runner_account_home", return_value=str(self.root)), \
                patch.object(lt, "__file__", str(self.root) + r"\lt15-test\lt.py"):
            self.assertTrue(records._registration_args(
                ["powershell.exe", "-NoProfile", "-Command", G1_SUPERVISOR_SCRIPT],
                "supervise", {"task": "demo-notes"}, str(self.workspace), lt,
            ))

    def test_all_powershell_prefix_spellings(self):
        prefixes = (
            "$env:LT_HOME='fixture;literal'", "$env:PYTHONIOENCODING='utf-8'", "$env:PYTHONUTF8=\"1\"",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
            "[Console]::InputEncoding = [Text.Encoding]::UTF8",
            "$OutputEncoding = New-Object System.Text.UTF8Encoding $false",
            "$OutputEncoding = New-Object System.Text.UTF8Encoding($false)",
            "$OUTPUTENCODING = [SYSTEM.TEXT.UTF8ENCODING]::NEW($FALSE)",
            "chcp 65001", "chcp 65001 > $null", "chcp 65001 >$null", "CHCP 65001 | out-null",
            f"Set-Location '{self.workspace}'", "cd .", f'Set-Location -LiteralPath "{self.workspace}"',
        )
        for prefix in prefixes:
            for separator in ("; ", "\n", "\r\n"):
                with self.subTest(prefix=prefix, separator=separator):
                    self.assertTrue(self.matches(prefix + separator + self.command))

    def test_powershell_accepts_six_statements_and_rejects_seven(self):
        # LT-14 rejected these first four statements under its earlier cap of three.
        four = "$env:LT_HOME='x'; $env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'; $env:LT_HOME='y'; "
        self.assertTrue(self.matches(four + self.command))
        six = four + "cd .\nchcp 65001 | Out-Null; "
        self.assertTrue(self.matches(six + self.command))
        self.assertFalse(self.matches(six + "$OutputEncoding = [Text.Encoding]::UTF8; " + self.command))

    def test_new_prefixes_work_for_each_registration_kind(self):
        cases = (
            ("task", {"id": "fixture", "goal": "测试前缀"}, self.command),
            ("done", {"task": "fixture", "summary": "完成"}, "lt task done --id fixture --summary '完成'"),
            ("supervise", {"task": "fixture"}, "lt supervise --task fixture"),
            ("nudge", {"task": "fixture", "id": "nudge-fixture", "message": "继续"},
             "lt nudge --task fixture --id nudge-fixture --message '继续'"),
        )
        for kind, record, command in cases:
            for shell, prefix in (("pwsh.exe", "chcp 65001 > $null; "), ("sh", "export PYTHONUTF8=1\n")):
                with self.subTest(kind=kind, shell=shell):
                    self.assertTrue(records._registration_args(
                        [shell, "-c", prefix + command], kind, record, str(self.workspace), lt,
                    ))

    def test_powershell_rejects_unlisted_or_nonliteral_prefixes(self):
        prefixes = (
            f"Set-Location '{self.root}'", f"cd '{self.root}'; cd '{self.workspace}'",
            "Set-Location -LiteralPath '$PWD'", 'cd "$PWD"', "cd ..", "cd -(Get-Location)",
            "Set-Location -LiteralPath . extra", "cd .,. ",
            "[Console]::OutputEncoding = $x", "[Console]::OutputEncoding = $(Get-Location)",
            "[Console]::OtherEncoding = [Text.Encoding]::UTF8",
            "$OutputEncoding = [Text.Encoding]::Unicode", "$OutputEncoding = New-Object System.Text.UTF8Encoding $true",
            "$OutputEncoding = [System.Text.UTF8Encoding]::new((Get-Location))", "chcp 65000",
            "chcp 65001 >> $null", "chcp 65001 > result.txt", "chcp 65001 | Out-Null | Out-Null",
            "chcp 65001 | Out-Null -InputObject $null", "$env:OTHER='x'", "$env:LT_HOME=$(Get-Location)",
            "$env:LT_HOME='x’ ; Write-Output marker; $env:LT_HOME=‘y'",
        )
        for prefix in prefixes:
            with self.subTest(prefix=prefix):
                self.assertFalse(self.matches(prefix + "; " + self.command))

    def test_powershell_wildcards_require_literal_path(self):
        workspace = self.workspace / "[work]"
        workspace.mkdir()
        self.assertTrue(self.matches(f"Set-Location -LiteralPath '{workspace}'; " + self.command, workspace=workspace))
        self.assertFalse(self.matches(f"Set-Location '{workspace}'; " + self.command, workspace=workspace))

    def test_posix_literal_exports_and_location(self):
        workspace = self.workspace.as_posix()
        prefixes = (
            "export PYTHONUTF8=1", 'export PYTHONIOENCODING="utf-8"', "export LT_HOME='value; fixture'",
            "export LT_HOME=", "export LT_HOME=one' ; two'", r"export LT_HOME=one\ two",
            f"cd '{workspace}'", "cd ./",
        )
        for prefix in prefixes:
            for separator in ("; ", "\n"):
                with self.subTest(prefix=prefix, separator=separator):
                    self.assertTrue(self.matches(prefix + separator + self.command, "bash"))

    def test_posix_prefix_budget_includes_inline_assignments(self):
        statements = (
            "export LT_HOME=x\n", "cd .; ", "export PYTHONIOENCODING=utf-8\n",
            "export PYTHONUTF8=1; ", "cd .; ", "export LT_HOME=y; ", "export PYTHONUTF8=1; ",
        )
        assignments = ("LT_HOME=x ", "PYTHONIOENCODING=utf-8 ", "PYTHONUTF8=1 ", "LT_HOME=y ")
        cases = ((6, 0, True), (7, 0, False), (5, 1, True), (6, 1, False),
                 (3, 3, True), (4, 3, False), (1, 4, False))
        for standalone_count, inline_count, expected in cases:
            with self.subTest(standalone=standalone_count, inline=inline_count):
                prefix = "".join(statements[:standalone_count] + assignments[:inline_count])
                self.assertEqual(self.matches(prefix + self.command, "bash"), expected)

    def test_posix_rejects_unlisted_or_nonliteral_prefixes(self):
        prefixes = (
            f"cd '{self.root.as_posix()}'", f"cd '{self.root.as_posix()}'; cd '{self.workspace.as_posix()}'",
            "cd ..", "cd ~", 'cd "$PWD"', "cd $(pwd)", "cd . extra", "cd . || true",
            "export OTHER=x", "export LT_HOME=x PYTHONUTF8=1", "export LT_HOME=y > result.txt",
            "export LT_HOME=$(pwd)", "export LT_HOME=`pwd`", "export LT_HOME=$x", "export LT_HOME=~",
            "export LT_HOME=x && true", "chcp 65001", "$env:LT_HOME='fixture'",
        )
        for prefix in prefixes:
            with self.subTest(prefix=prefix):
                self.assertFalse(self.matches(prefix + "; " + self.command, "bash"))

    def test_operators_and_trailing_statements_remain_rejected(self):
        for shell, prefix in (("pwsh.exe", "chcp 65001; "), ("bash", "export PYTHONUTF8=1; ")):
            for suffix in (";", "; echo extra", "\ntrue", " | echo extra", " > result.txt", " && true"):
                with self.subTest(shell=shell, suffix=suffix):
                    self.assertFalse(self.matches(prefix + self.command + suffix, shell))
            self.assertFalse(self.matches(prefix + self.command.replace("'测试前缀'", '"$(echo test)"'), shell))
            self.assertFalse(self.matches(prefix + self.command.replace("'测试前缀'", '"$x"'), shell))


if __name__ == "__main__":
    unittest.main()
