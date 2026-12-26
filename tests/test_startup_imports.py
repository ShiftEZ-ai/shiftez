import subprocess
import sys


def test_command_module_does_not_load_solver_at_import_time():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import apps.api.commands; print('ortools' in sys.modules, 'openpyxl' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    assert result.stdout.strip() == "False False"
