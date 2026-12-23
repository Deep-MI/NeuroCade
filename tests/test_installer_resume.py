"""Resumable verified release downloads in the Apptainer installer library."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LIBRARY = REPO_ROOT / "scripts/lib/apptainer_artifacts.sh"
PAYLOAD = bytes(range(256)) * 400

# A curl stand-in that honours `--continue-at -` by appending the asset's bytes
# past the existing file size. Each call consumes one line of $CURL_PLAN:
# "full" sends the rest, "drop:N" sends N bytes then fails like a dropped
# connection (exit 18), "norange" fails like a server without range support.
FAKE_CURL = r"""#!/usr/bin/env bash
continue_at=0
while (( $# )); do
  case "$1" in
    -o) target="$2"; shift 2 ;;
    --continue-at) continue_at=1; shift 2 ;;
    *://*) url="$1"; shift ;;
    *) shift ;;
  esac
done
source_file="$ASSETS/${url##*/}"
offset=0
if (( continue_at )) && [[ -f "$target" ]]; then offset=$(wc -c <"$target" | tr -d ' '); fi
printf '%s\n' "$offset" >>"$CALLS"
step="$(sed -n 1p "$CURL_PLAN")"
sed -i.bak 1d "$CURL_PLAN"
case "$step" in
  norange) (( offset > 0 )) && exit 33 ;;
  drop:*) tail -c +"$((offset + 1))" "$source_file" | head -c "${step#drop:}" >>"$target"; exit 18 ;;
esac
total=$(wc -c <"$source_file" | tr -d ' ')
(( offset >= total )) && exit 0
tail -c +"$((offset + 1))" "$source_file" >>"$target"
"""


def _download(tmp_path: Path, plan: list[str], *, digest: str | None = None, partial: bytes | None = None):
    assets = tmp_path / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "app.sif").write_bytes(PAYLOAD)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "curl").write_text(FAKE_CURL, encoding="utf-8")
    (bin_dir / "curl").chmod(0o755)
    (bin_dir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (bin_dir / "sleep").chmod(0o755)
    plan_file = tmp_path / "plan"
    plan_file.write_text("".join(f"{step}\n" for step in plan), encoding="utf-8")
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    target = tmp_path / "release" / "app.sif"
    target.parent.mkdir(exist_ok=True)
    if partial is not None:
        (target.parent / "app.sif.download").write_bytes(partial)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "ASSETS": str(assets),
        "CURL_PLAN": str(plan_file),
        "CALLS": str(calls),
    }
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -e; source "$1"; download_verified_release_file "$2" "$3" "$4"',
            "resume-test",
            str(LIBRARY),
            "https://github.com/Deep-MI/NeuroCade/releases/download/v1/app.sif",
            str(target),
            digest or hashlib.sha256(PAYLOAD).hexdigest(),
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
    )
    offsets = [int(line) for line in calls.read_text().split()]
    return result, target, offsets


@pytest.fixture(autouse=True)
def _require_sha256sum() -> None:
    if subprocess.run(["bash", "-c", "command -v sha256sum"], capture_output=True).returncode != 0:
        pytest.skip("sha256sum is not installed")


def test_dropped_download_continues_from_received_bytes(tmp_path: Path) -> None:
    result, target, offsets = _download(tmp_path, ["drop:30000", "drop:40000", "full"])

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == PAYLOAD
    assert offsets == [0, 30000, 70000]
    assert not target.with_name("app.sif.download").exists()


def test_failed_run_keeps_partial_file_for_the_next_run(tmp_path: Path) -> None:
    result, target, offsets = _download(tmp_path, ["drop:1000", "drop:0", "drop:0", "drop:0", "drop:0"])

    assert result.returncode == 1
    assert "rerun to continue" in result.stderr
    assert offsets == [0, 1000, 1000, 1000, 1000]
    partial = target.with_name("app.sif.download")
    assert partial.read_bytes() == PAYLOAD[:1000]

    result, target, offsets = _download(tmp_path, ["full"], partial=partial.read_bytes())
    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == PAYLOAD
    assert offsets == [1000]


def test_partial_of_another_file_is_replaced_once(tmp_path: Path) -> None:
    result, target, offsets = _download(tmp_path, ["full", "full"], partial=b"stale bytes")

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == PAYLOAD
    assert offsets == [11, 0]


def test_server_without_range_support_restarts_the_download(tmp_path: Path) -> None:
    result, target, offsets = _download(tmp_path, ["norange", "full"], partial=PAYLOAD[:500])

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == PAYLOAD
    assert offsets == [500, 0]


def test_checksum_mismatch_of_a_fresh_download_fails_without_keeping_it(tmp_path: Path) -> None:
    result, target, offsets = _download(tmp_path, ["full", "full"], digest="0" * 64)

    assert result.returncode == 1
    assert "Checksum verification failed for app.sif" in result.stderr
    assert offsets == [0]
    assert not target.exists()
    assert not target.with_name("app.sif.download").exists()


def test_attempts_that_make_progress_do_not_count_against_the_limit(tmp_path: Path) -> None:
    result, target, offsets = _download(tmp_path, ["drop:5000"] * 6 + ["full"])

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == PAYLOAD
    assert offsets == [5000 * n for n in range(7)]


def test_proxy_that_ignores_ranges_and_drops_connections_gives_up(tmp_path: Path) -> None:
    """Resuming keeps failing with 33, so whole downloads are counted until the limit."""
    plan = ["drop:1000", "norange", "drop:1000", "norange"] + ["drop:1000"] * 20

    result, target, offsets = _download(tmp_path, plan)

    assert result.returncode == 1
    # Two resume refusals, then four whole-file attempts that each fail.
    assert offsets == [0, 1000, 0, 1000, 0, 0, 0, 0]
    assert not target.exists()
    assert not target.with_name("app.sif.download").exists()


def test_proxy_that_ignores_ranges_still_completes_a_whole_download(tmp_path: Path) -> None:
    result, target, offsets = _download(tmp_path, ["drop:1000", "norange", "drop:1000", "norange", "drop:1000", "full"])

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == PAYLOAD
    assert offsets == [0, 1000, 0, 1000, 0, 0]
