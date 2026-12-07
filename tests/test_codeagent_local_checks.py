import sys
import time

import pytest


def test_exact_argv_runs_in_workspace_and_records_observed_output(tmp_path):
    from app.services.codeagent_local_checks import LocalCheckRunner

    argv = [sys.executable, "-c", "import os,sys; print(os.getcwd()); print(sys.argv[1]); sys.exit(7)", "a & b"]
    runner = LocalCheckRunner(tmp_path, allowed_commands=[argv])
    denied = runner.run([*argv[:-1], "changed"])
    assert denied["status"] == "denied"
    record = runner.run(argv, change_sequence=3)
    assert record["status"] == "failed"
    assert record["argv"] == argv
    assert record["exit_code"] == 7
    assert record["change_sequence"] == 3
    assert str(tmp_path) in record["output"]
    assert "a & b" in record["output"]
    assert runner.records == [denied, record]


def test_confirmation_can_decline_and_shell_wrappers_are_invalid(tmp_path):
    from app.services.codeagent_local_checks import LocalCheckRunner

    runner = LocalCheckRunner(tmp_path, approve=lambda argv: False)
    assert runner.run([sys.executable, "-V"])["status"] == "denied"
    argv = ["cmd.exe", "/c", "exit 0"]
    assert LocalCheckRunner(tmp_path, allowed_commands=[argv]).run(argv)["status"] == "invalid"


def test_output_is_bounded_and_redacted(tmp_path):
    from app.services.codeagent_local_checks import LocalCheckRunner

    argv = [sys.executable, "-c", "print('api_key=' + 'sensitive-value'); print('z' * 20000)"]
    record = LocalCheckRunner(tmp_path, allowed_commands=[argv], max_output_bytes=100).run(argv)
    assert record["status"] == "passed"
    assert record["truncated"]
    assert len(record["output"].encode()) <= 100
    assert "sensitive-value" not in record["output"]
    assert "api_key=[REDACTED]" in record["output"]


@pytest.mark.parametrize("stop", ["timed_out", "cancelled", "interrupted"])
def test_active_check_terminates_process_tree(tmp_path, stop):
    from app.services.codeagent_local_checks import LocalCheckRunner

    marker = tmp_path / "child-finished"
    started = tmp_path / "child-started"
    completion_code = (
        f"from pathlib import Path; import time; Path({str(started)!r}).touch(); "
        f"time.sleep(2); Path({str(marker)!r}).touch()"
    )
    argv = [
        sys.executable, "-c",
        "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', sys.argv[1]]); time.sleep(30)",
        completion_code,
    ]
    def cancelled():
        if not started.exists():
            return False
        if stop == "interrupted":
            raise KeyboardInterrupt()
        return stop == "cancelled"

    runner = LocalCheckRunner(tmp_path, allowed_commands=[argv], timeout_seconds=1, cancelled=cancelled)
    if stop == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            runner.run(argv)
        record, = runner.records
    else:
        record = runner.run(argv)
    assert record["status"] == ("timed_out" if stop == "timed_out" else "cancelled")
    assert record["exit_code"] is not None
    assert started.exists()
    time.sleep(2)
    assert not marker.exists()


def test_completed_check_reaps_background_descendant(tmp_path):
    from app.services.codeagent_local_checks import LocalCheckRunner

    marker = tmp_path / "orphan-finished"
    started = tmp_path / "orphan-started"
    child = (
        f"from pathlib import Path; import time; Path({str(started)!r}).touch(); "
        f"time.sleep(1); Path({str(marker)!r}).touch()"
    )
    parent = (
        "import subprocess,sys,time; from pathlib import Path; "
        "subprocess.Popen([sys.executable,'-c',sys.argv[1]],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
        "\nwhile not Path(sys.argv[2]).exists(): time.sleep(.01)"
    )
    argv = [sys.executable, "-c", parent, child, str(started)]
    result = LocalCheckRunner(tmp_path, allowed_commands=[argv]).run(argv)
    assert result["status"] == "passed"
    assert started.exists()
    time.sleep(1.2)
    assert not marker.exists()
