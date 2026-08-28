#!/usr/bin/env python3
"""Prove the stock-Codex Stop reporter emits only fresh native measurements."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from _harness import Results, preflight, run_hook


def _event(timestamp: str, event_type: str, **payload: Any) -> dict[str, Any]:
    return {"timestamp": timestamp, "type": event_type, "payload": payload}


def _transcript(
    path: Path,
    *,
    after_compaction: bool = True,
    second_positive: bool = False,
    first_post_boundary_timestamp: str = "2026-08-22T20:00:04.000Z",
) -> None:
    rows = [
        _event(
            "2026-08-22T20:00:00.000Z",
            "session_meta",
            id="thread-1",
            model_provider="openai",
        ),
        _event(
            "2026-08-22T20:00:01.000Z",
            "turn_context",
            model="gpt-5.6-sol",
            effort="xhigh",
        ),
        _event(
            "2026-08-22T20:00:02.000Z",
            "event_msg",
            type="token_count",
            info={
                "last_token_usage": {
                    "input_tokens": 200_000,
                    "cached_input_tokens": 190_000,
                    "cache_write_input_tokens": 0,
                },
                "model_context_window": 258_400,
            },
        ),
        _event("2026-08-22T20:00:03.000Z", "event_msg", type="context_compacted"),
    ]
    if after_compaction:
        rows.append(
            _event(
                first_post_boundary_timestamp,
                "event_msg",
                type="token_count",
                info={
                    "last_token_usage": {
                        "input_tokens": 25_844,
                        "cached_input_tokens": 24_576,
                        "cache_write_input_tokens": 0,
                    },
                    "model_context_window": 258_400,
                },
            )
        )
    if second_positive:
        rows.append(
            _event(
                "2026-08-22T20:00:05.000Z",
                "event_msg",
                type="token_count",
                info={
                    "last_token_usage": {
                        "input_tokens": 31_337,
                        "cached_input_tokens": 30_000,
                        "cache_write_input_tokens": 0,
                    },
                    "model_context_window": 258_400,
                },
            )
        )
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _fake_cli(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

capture_path = Path(os.environ["REPORT_CAPTURE_PATH"])
state_path = Path(os.environ["REPORT_STATE_PATH"])
process_key = sys.argv[2]
parameters = json.loads(sys.argv[3])
state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None

if process_key == "plugin::agent_messaging_plugin::session_context_status_history":
    entries = [] if state is None else [state]
    data = {"resolved": bool(entries), "entries": entries}
elif process_key == "plugin::agent_messaging_plugin::report_context_status":
    captures = (
        json.loads(capture_path.read_text(encoding="utf-8"))
        if capture_path.exists()
        else []
    )
    captures.append(parameters)
    capture_path.write_text(json.dumps(captures), encoding="utf-8")
    state_path.write_text(json.dumps({
        "claude_session_id": parameters["runtime_session_id"],
        "reading_at": parameters.get("reading_at"),
    }), encoding="utf-8")
    data = {"status": "recorded"}
else:
    raise SystemExit(f"unexpected process key: {process_key}")

print(json.dumps({
    "status": "completed",
    "result": {"success": True, "data": data},
}))
""",
        encoding="utf-8",
    )
    os.chmod(path, 0o700)


def _fresh_clear_transcript(path: Path) -> None:
    rows = [
        _event(
            "2026-08-22T20:10:00.000Z",
            "session_meta",
            id="thread-1",
            model_provider="openai",
        ),
        _event(
            "2026-08-22T20:10:01.000Z",
            "turn_context",
            model="gpt-5.6-sol",
            effort="xhigh",
        ),
        _event(
            "2026-08-22T20:10:02.000Z",
            "event_msg",
            type="token_count",
            info={
                "last_token_usage": {
                    "input_tokens": 18_000,
                    "cached_input_tokens": 0,
                    "cache_write_input_tokens": 0,
                },
                "model_context_window": 258_400,
            },
        ),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _payload(transcript: Path) -> str:
    return json.dumps(
        {
            "hook_event_name": "Stop",
            "session_id": "thread-1",
            "transcript_path": str(transcript),
            "model": "gpt-5.6-sol",
        }
    )


def _env(fake_cli: Path, capture: Path, state: Path) -> dict[str, str]:
    return {
        "AGENT_INSTANCE_ID": "agi-test",
        "AGENT_SESSION_ID": "ases-test",
        "AGENT_WAKE_CLI": str(fake_cli),
        "REPORT_CAPTURE_PATH": str(capture),
        "REPORT_STATE_PATH": str(state),
    }


def _reported_parameters(capture: Path, index: int = -1) -> dict[str, Any]:
    captured = json.loads(capture.read_text(encoding="utf-8"))
    value: Any = captured[index]
    assert isinstance(value, dict)
    return value


def _report_count(capture: Path) -> int:
    if not capture.exists():
        return 0
    value = json.loads(capture.read_text(encoding="utf-8"))
    assert isinstance(value, list)
    return len(value)


def main() -> int:
    preflight()
    res = Results("Codex context-status reporter")
    with tempfile.TemporaryDirectory(prefix="codex-context-reporter-") as raw_tmp:
        tmp = Path(raw_tmp)
        transcript = tmp / "transcript.jsonl"
        fake_cli = tmp / "solet"
        capture = tmp / "capture.json"
        state = tmp / "state.json"
        _fake_cli(fake_cli)

        _transcript(transcript, second_positive=True)
        proc = run_hook(
            "context_status_reporter.py",
            env=_env(fake_cli, capture, state),
            stdin=_payload(transcript),
        )
        res.check(proc.returncode == 0, "fresh post-compaction report succeeds", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "successful Stop output is inert JSON", proc.stdout)
        res.check(capture.is_file(), "fresh measurement invokes the reporting verb")
        if capture.is_file():
            params = _reported_parameters(capture)
            expected = {
                "agent_instance_id": "agi-test",
                "agent_session_id": "ases-test",
                "runtime_session_id": "thread-1",
                "provider": "openai",
                "runtime": "codex",
                "model": "gpt-5.6-sol",
                "effort": "xhigh",
                "current_tokens": 25_844,
                "ceiling": 258_400,
                "reading_at": "2026-08-22T20:00:04.000Z",
                "cache_read_tokens": 24_576,
                "cache_write_tokens": 0,
                "reporter_surface": "vendored",
                "reporter_generation": 2,
            }
            for key, value in expected.items():
                res.check(params.get(key) == value, f"report carries native {key}", repr(params.get(key)))
            res.check("cache_cold" not in params, "one cache counter never invents cold state")
            res.check("cache_overage_signature" not in params, "one call never invents overage")
            measured_at = params.get("measured_at")
            res.check(
                isinstance(measured_at, str) and measured_at.endswith("+00:00"),
                "report carries an explicit UTC measurement clock",
                repr(measured_at),
            )

        proc = run_hook(
            "context_status_reporter.py",
            env=_env(fake_cli, capture, state),
            stdin=_payload(transcript),
        )
        res.check(proc.returncode == 0, "unchanged later Stop is a safe no-op", proc.stderr)
        res.check(
            _report_count(capture) == 1,
            "unchanged later Stop never republishes the consumed reading identity",
            f"report calls={_report_count(capture)}",
        )

        capture.unlink(missing_ok=True)
        state.unlink(missing_ok=True)
        _transcript(transcript, after_compaction=False)
        proc = run_hook(
            "context_status_reporter.py",
            env=_env(fake_cli, capture, state),
            stdin=_payload(transcript),
        )
        res.check(proc.returncode == 0, "pre-compaction-only measurement is a safe no-op", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "stale-only Stop output is inert JSON", proc.stdout)
        res.check(not capture.exists(), "stale pre-compaction measurement is never reported")

        _fresh_clear_transcript(transcript)
        proc = run_hook(
            "context_status_reporter.py",
            env=_env(fake_cli, capture, state),
            stdin=_payload(transcript),
        )
        res.check(proc.returncode == 0, "fresh post-clear transcript reports", proc.stderr)
        res.check(capture.is_file(), "first positive post-clear reading invokes the verb")
        if capture.is_file():
            clear_params = _reported_parameters(capture)
            res.check(clear_params.get("current_tokens") == 18_000, "post-clear C is native")
            res.check(clear_params.get("cache_read_tokens") == 0, "cold-by-construction counter stays data")
            res.check("cache_cold" not in clear_params, "post-clear does not misclassify cache expiry")

        for bad_clock in ("garbage-clock", "2026-08-22T20:00:04"):
            capture.unlink(missing_ok=True)
            state.unlink(missing_ok=True)
            _transcript(transcript, first_post_boundary_timestamp=bad_clock)
            proc = run_hook(
                "context_status_reporter.py",
                env=_env(fake_cli, capture, state),
                stdin=_payload(transcript),
            )
            res.check(
                proc.returncode != 0,
                f"empty history rejects malformed first reading clock {bad_clock!r}",
                proc.stderr,
            )
            res.check(
                not capture.exists(),
                f"empty history never delivers malformed first reading clock {bad_clock!r}",
            )

            state.write_text(
                json.dumps({
                    "claude_session_id": "previous-runtime",
                    "reading_at": "2026-08-22T20:00:03.000Z",
                }),
                encoding="utf-8",
            )
            proc = run_hook(
                "context_status_reporter.py",
                env=_env(fake_cli, capture, state),
                stdin=_payload(transcript),
            )
            res.check(
                proc.returncode != 0,
                f"new runtime rejects malformed reading clock {bad_clock!r}",
                proc.stderr,
            )
            res.check(
                not capture.exists(),
                f"new runtime never delivers malformed reading clock {bad_clock!r}",
            )

        capture.unlink(missing_ok=True)
        state.unlink(missing_ok=True)
        proc = run_hook("context_status_reporter.py", stdin=_payload(transcript))
        res.check(proc.returncode == 0, "non-fleet session is deliberately unarmed", proc.stderr)
        res.check(proc.stdout.strip() == "{}", "unarmed Stop output is inert JSON", proc.stdout)
        res.check(not capture.exists(), "unarmed hook never calls the platform")

        _transcript(transcript)
        bad_payload = json.loads(_payload(transcript))
        bad_payload["session_id"] = "wrong-thread"
        proc = run_hook(
            "context_status_reporter.py",
            env=_env(fake_cli, capture, state),
            stdin=json.dumps(bad_payload),
        )
        res.check(proc.returncode != 0, "session/transcript identity mismatch fails loud")
        res.check(not capture.exists(), "identity mismatch never reports another transcript")

    return res.finish()


if __name__ == "__main__":
    raise SystemExit(main())
