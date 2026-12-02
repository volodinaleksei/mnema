"""SMB-маунт должен быть записываемым для uid контейнеров (10001)."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "smb-mount.sh"


def test_fstab_line_sets_container_uid_and_gid():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "uid=$SMB_UID,gid=$SMB_GID" in text
    assert 'SMB_UID="${SMB_UID:-10001}"' in text
    assert 'SMB_GID="${SMB_GID:-10001}"' in text


def test_write_probe_runs_as_container_uid():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "setpriv --reuid=\"$SMB_UID\"" in text


def test_smb_mount_script_is_valid_bash():
    res = subprocess.run(["bash", "-n", str(SCRIPT)],
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
