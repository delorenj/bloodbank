"""I-17 phase 1: seat-voice (seat_voice.py, concerns seat-voice) speaks the operator's own Claude turns in the PM's voice."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HUB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HUB))
import seat_voice as sv

NY = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 18, 12, 0, tzinfo=NY)
NIGHT = datetime(2026, 12, 18, 23, 30, tzinfo=NY)
EARLY = datetime(2026, 12, 18, 7, 59, tzinfo=NY)
EIGHT = datetime(2026, 12, 18, 8, 0, tzinfo=NY)
TEN_PM = datetime(2026, 12, 18, 22, 0, tzinfo=NY)

FLUME_STUB = """#!/bin/sh
echo "$@" >> "$SEAT_VOICE_TEST_DIR/flume.calls"
case "$5" in
  */flume*) cat <<'EOF'
{"ok": true, "employee": "flume-pm", "project": {"repo": "flume", "path": "/x/flume"}, "speaks": {"voice": "daddy-pig", "provider": "vox", "source": "pinned"}}
EOF
  ;;
  */other*) cat <<'EOF'
{"ok": true, "employee": "other-pm", "project": {"repo": "other", "path": "/x/other"}, "speaks": {"voice": "rick", "provider": "vox", "source": "pinned"}}
EOF
  ;;
  */broken*) echo "boom" >&2; exit 3 ;;
  *) cat <<'EOF'
{"ok": false, "blockers": [{"code": "no-project-pm", "detail": "No PM owns it"}]}
EOF
  exit 1 ;;
esac
"""

EARSHOT_STUB = """#!/bin/sh
echo "$@" >> "$SEAT_VOICE_TEST_DIR/earshot.calls"
cat > "$SEAT_VOICE_TEST_DIR/earshot.stdin.$$"
[ -n "$SEAT_VOICE_TEST_SAY_SLEEP" ] && sleep "$SEAT_VOICE_TEST_SAY_SLEEP"
echo "$(date +%s.%N) end" >> "$SEAT_VOICE_TEST_DIR/earshot.times"
[ -n "$SEAT_VOICE_TEST_SAY_FAIL" ] && { echo "vox 401" >&2; exit 1; }
exit 0
"""


def user(text, origin=None, **extra) -> dict:
    entry = {"type": "user", "isSidechain": False, "message": {"role": "user", "content": text}, **extra}
    if origin is not None:
        entry["origin"] = {"kind": origin}
    return entry


TOOL_RESULT = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}
ASSISTANT = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}}


class Env:
    """A temp world: state dir, config, a live process standing in for the Claude pane, stub flume and earshot."""

    def __init__(self, test: unittest.TestCase, pane: dict | None = None, kind: str = "interactive", enabled: dict | None = None):
        self.dir = Path(tempfile.mkdtemp(prefix="seat-voice-test-"))
        test.addCleanup(self.close)
        self.pane = None
        child_env = {"PATH": "/usr/bin:/bin", "ZELLIJ_PANE_ID": "7"} if pane is None else pane
        self.pane = subprocess.Popen(["sleep", "300"], env=child_env)
        for _ in range(100):
            if sv.proc_stat_start(self.pane.pid):
                break
            time.sleep(0.01)
        (self.dir / "sessions").mkdir()
        self.session_file = self.dir / "sessions" / f"{self.pane.pid}.json"
        self.session_file.write_text(json.dumps({"pid": self.pane.pid, "procStart": sv.proc_stat_start(self.pane.pid), "kind": kind}))
        for name, body in (("flume", FLUME_STUB), ("earshot", EARSHOT_STUB)):
            (self.dir / f"stub-{name}").write_text(body)
            (self.dir / f"stub-{name}").chmod(0o755)
        self.config = self.dir / "seat-voice.json"
        self.config.write_text(json.dumps(enabled if enabled is not None else {"enabled": True, "projects": ["flume"]}))
        self.transcript = self.dir / "transcript.jsonl"
        self.write_transcript(user("let's refactor the README", "human"), ASSISTANT)
        self.vars = {
            "SEAT_VOICE_STATE_DIR": str(self.dir / "state"), "SEAT_VOICE_CONFIG": str(self.config),
            "SEAT_VOICE_SESSIONS_DIR": str(self.dir / "sessions"), "SEAT_VOICE_FLUME": str(self.dir / "stub-flume"),
            "SEAT_VOICE_EARSHOT": str(self.dir / "stub-earshot"), "SEAT_VOICE_TEST_DIR": str(self.dir),
            "SEAT_VOICE_DEBOUNCE_S": "0.05", "BB_HOOK_AGENT_PID": str(self.pane.pid),
            "BB_HOOK_AGENT_START": sv.proc_stat_start(self.pane.pid) or "", "ZELLIJ_PANE_ID": "7", "PATH": "/usr/bin:/bin",
        }
        self.project = self.dir / "flume"
        self.project.mkdir()
        (self.dir / "other").mkdir()
        (self.dir / "nobody").mkdir()

    def close(self) -> None:
        if self.pane:
            self.pane.kill()
            self.pane.wait()
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_transcript(self, *entries: dict) -> None:
        self.transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

    def payload(self, **over) -> dict:
        return {"session_id": "s-1234567890", "cwd": str(self.project), "transcript_path": str(self.transcript),
                "last_assistant_message": "We refactored the README. All done.", **over}

    def run(self, now=NOON, spawn=None, **over) -> dict:
        spawned: list = []
        out = sv.handle({}, self.payload(**over), env=self.vars, now=now, spawn=spawn or (lambda argv, env: spawned.append(argv)))
        self.spawned = spawned
        return out

    def log(self) -> str:
        path = self.dir / "state" / "seat-voice.log"
        return path.read_text() if path.exists() else ""

    def calls(self, name: str) -> list[str]:
        path = self.dir / f"{name}.calls"
        return path.read_text().splitlines() if path.exists() else []


class GateTests(unittest.TestCase):
    def assertSkip(self, env: Env, out: dict, reason: str) -> None:
        self.assertEqual(out["_hook_hub"]["status"], "skipped", out)
        self.assertEqual(out["_hook_hub"]["reason"], reason)
        self.assertEqual(env.spawned, [], "a skipped turn must not start a worker")
        self.assertIn(f"skip reason={reason}", env.log())

    def test_passing_turn_starts_a_worker_and_returns_at_once(self):
        env = Env(self)
        started = time.monotonic()
        out = env.run()
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(out["_hook_hub"]["status"], "succeeded")
        self.assertEqual(len(env.spawned), 1)
        argv = env.spawned[0]
        self.assertEqual(argv[1:2], [str(HUB / "seat_voice.py")])
        self.assertEqual(argv[2], "--worker")

    def test_kill_switch_missing_file_is_off(self):
        env = Env(self)
        env.config.unlink()
        self.assertSkip(env, env.run(), "disabled")

    def test_kill_switch_disabled_and_malformed_are_off(self):
        env = Env(self, enabled={"enabled": False, "projects": ["*"]})
        self.assertSkip(env, env.run(), "disabled")
        env.config.write_text("{nope")
        self.assertSkip(env, env.run(session_id="other-session"), "disabled")
        env.config.write_text(json.dumps({"enabled": "yes", "projects": ["*"]}))
        self.assertSkip(env, env.run(session_id="third-session"), "disabled")

    def test_empty_and_silent_text_skip(self):
        env = Env(self)
        self.assertSkip(env, env.run(last_assistant_message="  \n"), "empty_text")
        self.assertSkip(env, env.run(last_assistant_message="NO_REPLY", session_id="b"), "silent_marker")

    def test_a_skip_reason_is_logged_once_per_session(self):
        env = Env(self)
        env.run(now=NIGHT)
        env.run(now=NIGHT)
        env.run(now=NIGHT)
        self.assertEqual(env.log().count("reason=quiet_hours"), 1)
        env.run(last_assistant_message="")
        env.run(now=NIGHT)
        self.assertEqual(env.log().count("reason=quiet_hours"), 2, "a different reason in between re-arms the log")

    def test_quiet_hours_boundaries(self):
        self.assertTrue(sv.in_quiet_hours(TEN_PM))
        self.assertTrue(sv.in_quiet_hours(NIGHT))
        self.assertTrue(sv.in_quiet_hours(EARLY))
        self.assertFalse(sv.in_quiet_hours(EIGHT))
        self.assertFalse(sv.in_quiet_hours(NOON))
        # 02:00 UTC on 18 Dec is 21:00 in New York: not quiet; 03:30 UTC is 22:30: quiet.
        self.assertFalse(sv.in_quiet_hours(datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)))
        self.assertTrue(sv.in_quiet_hours(datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc)))

    def test_quiet_hours_skip(self):
        env = Env(self)
        self.assertSkip(env, env.run(now=NIGHT), "quiet_hours")

    def test_not_an_agent_process(self):
        env = Env(self)
        env.vars.pop("BB_HOOK_AGENT_PID")
        self.assertSkip(env, env.run(), "no_agent_pid")
        env.vars["BB_HOOK_AGENT_PID"] = "999999999"
        self.assertSkip(env, env.run(session_id="b"), "agent_gone")

    def test_session_file_gates(self):
        env = Env(self)
        env.session_file.unlink()
        self.assertSkip(env, env.run(), "no_session_file")
        env.session_file.write_text(json.dumps({"procStart": "1", "kind": "interactive"}))
        self.assertSkip(env, env.run(session_id="b"), "stale_session_file")
        env.session_file.write_text("not json")
        self.assertSkip(env, env.run(session_id="c"), "no_session_file")

    def test_headless_and_bg_sessions_are_not_attended(self):
        for kind in ("bg", "sdk-cli", "headless"):
            env = Env(self, kind=kind)
            self.assertSkip(env, env.run(), "not_interactive")

    def test_hook_start_that_disagrees_with_proc_is_a_reused_pid(self):
        env = Env(self)
        env.vars["BB_HOOK_AGENT_START"] = "12345"
        self.assertSkip(env, env.run(), "stale_agent")

    def test_zellij_pane_is_required_in_the_agent_environment(self):
        env = Env(self, pane={"PATH": "/usr/bin:/bin"})
        env.vars.pop("ZELLIJ_PANE_ID")
        self.assertSkip(env, env.run(), "no_zellij_pane")

    def test_the_agents_own_environment_beats_a_polluted_handler_env(self):
        # The handler env claims a pane; the agent process has none (a hub started from a pane, a mislabelled forward).
        env = Env(self, pane={"PATH": "/usr/bin:/bin"})
        self.assertEqual(env.vars["ZELLIJ_PANE_ID"], "7")
        self.assertSkip(env, env.run(), "no_zellij_pane")

    def test_bmad_loop_and_tmux_sessions_are_not_attended(self):
        env = Env(self, pane={"PATH": "/usr/bin:/bin", "ZELLIJ_PANE_ID": "7", "BMAD_LOOP_SOMETHING_NEW": "1"})
        self.assertSkip(env, env.run(), "bmad_loop")
        env = Env(self, pane={"PATH": "/usr/bin:/bin", "ZELLIJ_PANE_ID": "7", "TMUX": "/tmp/tmux-1/default,1,0"})
        self.assertSkip(env, env.run(), "tmux")

    def test_forwarded_names_count_even_when_the_agent_environ_is_unreadable(self):
        env = Env(self)
        real = sv.proc_environ
        sv.proc_environ = lambda pid: None
        self.addCleanup(setattr, sv, "proc_environ", real)
        env.vars["BMAD_LOOP_RUN_DIR"] = "/tmp/run"
        self.assertSkip(env, env.run(), "bmad_loop")
        del env.vars["BMAD_LOOP_RUN_DIR"]
        self.assertEqual(env.run(session_id="b")["_hook_hub"]["status"], "succeeded")

    def test_machine_prompts_are_not_spoken(self):
        cases = {
            "[crank] continue": None,
            "  [crank relay] my draft": None,
            "please do x\n[crank typed this]": None,
            "<task-notification><task-id>x</task-id>": None,
            "<agent-message from=a>hi": None,
            "Automatic message from the wake system": None,
            "Fallback wake: nothing happened": None,
            "This session is being continued from a previous conversation that ran out of context.": None,
            "a normal prompt": "task-notification",
        }
        for i, (text, origin) in enumerate(cases.items()):
            env = Env(self)
            env.write_transcript(user(text, origin), ASSISTANT)
            out = env.run()
            self.assertEqual(out["_hook_hub"]["status"], "skipped", text)
            self.assertIn("machine_prompt_", out["_hook_hub"]["reason"], text)

    def test_operator_prompt_found_behind_tool_results_and_meta_entries(self):
        env = Env(self)
        env.write_transcript(user("[crank] old nudge", "human"), user("do the thing", "human"), ASSISTANT, TOOL_RESULT, ASSISTANT,
                             user("<local-command-caveat>x", isMeta=True), TOOL_RESULT)
        self.assertEqual(env.run()["_hook_hub"]["status"], "succeeded")

    def test_list_content_prompts_and_origin_absent_are_the_operators(self):
        env = Env(self)
        env.write_transcript({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "plain words"}]}}, ASSISTANT)
        self.assertEqual(env.run()["_hook_hub"]["status"], "succeeded")

    def test_missing_or_empty_transcript_fails_closed(self):
        env = Env(self)
        env.transcript.unlink()
        self.assertSkip(env, env.run(), "no_prompt_in_transcript")
        env.write_transcript(ASSISTANT, TOOL_RESULT)
        self.assertSkip(env, env.run(session_id="b"), "no_prompt_in_transcript")

    def test_reverse_reader_spans_blocks(self):
        env = Env(self)
        big = "x" * 5000
        env.write_transcript(user("the real one", "human"), *[dict(ASSISTANT, pad=big) for _ in range(40)])
        found = []
        for line in sv.reverse_lines(str(env.transcript), block=4096):
            found.append(json.loads(line))
        self.assertEqual(len(found), 41)
        self.assertEqual(found[-1]["message"]["content"], "the real one")
        self.assertEqual(sv.last_user_prompt(str(env.transcript)), ("the real one", "human"))

    def test_cached_negative_answers_end_it_in_the_handler(self):
        env = Env(self)
        cwd = str(env.dir / "nobody")
        sv.write_json(Path(env.vars["SEAT_VOICE_STATE_DIR"]) / "pm-cache.json", {cwd: {"at": time.time(), "pm": None}})
        self.assertSkip(env, env.run(cwd=cwd), "no_pm")
        other = str(env.dir / "other")
        sv.write_json(Path(env.vars["SEAT_VOICE_STATE_DIR"]) / "pm-cache.json",
                      {other: {"at": time.time(), "pm": "other-pm", "voice": "rick", "repo": "other"}})
        self.assertSkip(env, env.run(cwd=other, session_id="b"), "project_not_enabled")

    def test_the_handler_itself_never_runs_flume(self):
        env = Env(self)
        env.run()
        self.assertEqual(env.calls("flume"), [])


class ResolveTests(unittest.TestCase):
    def test_flume_is_asked_for_the_directory_and_cached_ten_minutes(self):
        env = Env(self)
        cwd = str(env.project)
        first = sv.resolve_pm(env.vars, cwd, now=1000.0)
        self.assertEqual((first["pm"], first["voice"], first["repo"]), ("flume-pm", "daddy-pig", "flume"))
        self.assertEqual(env.calls("flume"), [f"identity voice project-pm --cwd {cwd} --json"])
        sv.resolve_pm(env.vars, cwd, now=1000.0 + 599)
        self.assertEqual(len(env.calls("flume")), 1, "cached")
        sv.resolve_pm(env.vars, cwd, now=1000.0 + 601)
        self.assertEqual(len(env.calls("flume")), 2, "expired after 10 minutes")

    def test_no_pm_is_cached_and_a_flume_failure_is_not(self):
        env = Env(self)
        nobody = str(env.dir / "nobody")
        self.assertEqual(sv.resolve_pm(env.vars, nobody, now=5.0)["pm"], None)
        sv.resolve_pm(env.vars, nobody, now=6.0)
        self.assertEqual(len(env.calls("flume")), 1)
        broken = env.dir / "broken"
        broken.mkdir()
        self.assertIn("error", sv.resolve_pm(env.vars, str(broken), now=5.0))
        sv.resolve_pm(env.vars, str(broken), now=6.0)
        self.assertEqual(len(env.calls("flume")), 3, "a failure is retried next turn")

    def test_project_list_matching(self):
        entry = {"pm": "flume-pm", "voice": "v", "repo": "flume"}
        self.assertIsNone(sv.pm_gate({"projects": ["flume"]}, entry))
        self.assertIsNone(sv.pm_gate({"projects": ["*"]}, entry))
        self.assertIsNone(sv.pm_gate({"projects": ["flume-pm"]}, entry))
        self.assertEqual(sv.pm_gate({"projects": ["other"]}, entry), "project_not_enabled")
        self.assertEqual(sv.pm_gate({"projects": []}, entry), "project_not_enabled")
        self.assertEqual(sv.pm_gate({"projects": ["*"]}, {"pm": None}), "no_pm")
        self.assertEqual(sv.pm_gate({"projects": ["*"]}, {"pm": "a-pm", "voice": None}), "no_voice")


class WorkerTests(unittest.TestCase):
    def job(self, env: Env, text="We refactored the README. All done.", cwd=None, token=None) -> str:
        token = token or os.urandom(4).hex()
        path = env.dir / f"job-{token}.json"
        path.write_text(json.dumps({"token": token, "cwd": cwd or str(env.project), "session_id": "s-1234567890", "text": text}))
        return str(path)

    def test_speaks_through_earshot_with_the_contract_flags_and_stdin(self):
        env = Env(self)
        self.assertEqual(sv.run_worker(self.job(env), env.vars, sleep=lambda s: None, now=NOON), "spoke")
        self.assertEqual(env.calls("earshot"), ["say --seat auto --summarize --voice daddy-pig --slug seat-flume-pm -"])
        stdin = [p.read_text() for p in env.dir.glob("earshot.stdin.*")]
        self.assertEqual(stdin, ["We refactored the README. All done."])
        self.assertRegex(env.log(), r"spoke pm=flume-pm voice=daddy-pig rc=0 ms=\d+ chars=\d+ session=s-123456")

    def test_a_failed_say_is_logged_with_its_reason(self):
        env = Env(self)
        env.vars["SEAT_VOICE_TEST_SAY_FAIL"] = "1"
        self.assertEqual(sv.run_worker(self.job(env), env.vars, sleep=lambda s: None, now=NOON), "failed")
        self.assertIn("failed pm=flume-pm", env.log())
        self.assertIn("vox 401", env.log())

    def test_project_not_enabled_never_calls_earshot(self):
        env = Env(self, enabled={"enabled": True, "projects": ["tolt"]})
        self.assertEqual(sv.run_worker(self.job(env), env.vars, sleep=lambda s: None, now=NOON), "project_not_enabled")
        self.assertEqual(env.calls("earshot"), [])
        self.assertIn("skip reason=project_not_enabled", env.log())

    def test_no_pm_skips(self):
        env = Env(self)
        self.assertEqual(sv.run_worker(self.job(env, cwd=str(env.dir / "nobody")), env.vars, sleep=lambda s: None, now=NOON), "no_pm")
        self.assertEqual(env.calls("earshot"), [])

    def test_star_enables_every_pm_project(self):
        env = Env(self, enabled={"enabled": True, "projects": ["*"]})
        self.assertEqual(sv.run_worker(self.job(env, cwd=str(env.dir / "other")), env.vars, sleep=lambda s: None, now=NOON), "spoke")
        self.assertIn("--voice rick --slug seat-other-pm", env.calls("earshot")[0])

    def test_kill_switch_flipped_during_the_debounce_wins(self):
        env = Env(self)
        sleep = lambda s: env.config.write_text(json.dumps({"enabled": False, "projects": ["flume"]}))
        self.assertEqual(sv.run_worker(self.job(env), env.vars, sleep=sleep, now=NOON), "disabled")
        self.assertEqual(env.calls("earshot"), [])

    def test_latest_wins_per_pm(self):
        env = Env(self)
        results = {}
        started = threading.Barrier(3)

        def worker(name: str, text: str) -> None:
            job = self.job(env, text=text, token=name)
            started.wait()
            results[name] = sv.run_worker(job, {**env.vars, "SEAT_VOICE_DEBOUNCE_S": "0.6"}, now=NOON)

        threads = [threading.Thread(target=worker, args=(n, t)) for n, t in (("a", "first"), ("b", "second"))]
        for t in threads:
            t.start()
        started.wait()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results.values()), ["spoke", "superseded"], results)
        self.assertEqual(len(env.calls("earshot")), 1)
        winner = [p.read_text() for p in env.dir.glob("earshot.stdin.*")]
        self.assertEqual(len(winner), 1)

    def test_a_burst_across_time_speaks_only_the_newest(self):
        env = Env(self)
        pending = Path(env.vars["SEAT_VOICE_STATE_DIR"]) / "pending" / "flume-pm.json"

        def newer_turn(seconds: float) -> None:  # a later turn writes its own token while this worker sleeps
            sv.write_json(pending, {"token": "newer", "at": time.time()})

        self.assertEqual(sv.run_worker(self.job(env, text="older"), env.vars, sleep=newer_turn, now=NOON), "superseded")
        self.assertEqual(env.calls("earshot"), [])
        self.assertEqual(sv.run_worker(self.job(env, text="newest", token="newer"), env.vars, sleep=lambda s: None, now=NOON), "spoke")

    def test_two_speaks_never_overlap(self):
        env = Env(self)
        env.vars["SEAT_VOICE_TEST_SAY_SLEEP"] = "0.5"
        env.vars["SEAT_VOICE_DEBOUNCE_S"] = "0"
        results = []
        # Different PMs would not contend; the same PM does. Two workers for flume-pm, each the newest at its own wake-up.
        first = self.job(env, text="one", token="one")

        def run_first() -> None:
            results.append(sv.run_worker(first, env.vars, now=NOON))

        t = threading.Thread(target=run_first)
        t.start()
        time.sleep(0.2)  # first holds the lock inside earshot
        results.append(sv.run_worker(self.job(env, text="two", token="two"), env.vars, now=NOON))
        t.join()
        self.assertEqual(sorted(results), ["spoke", "spoke"])
        times = [float(line.split()[0]) for line in (env.dir / "earshot.times").read_text().splitlines()]
        self.assertGreaterEqual(times[1] - times[0], 0.4, "the second say starts only after the first one ended")

    def test_worker_quiet_hours_recheck_after_the_debounce(self):
        env = Env(self)
        self.assertEqual(sv.run_worker(self.job(env), env.vars, sleep=lambda s: None, now=NIGHT), "quiet_hours")
        self.assertEqual(env.calls("earshot"), [])

    def test_text_is_cleaned_for_speech_and_bounded(self):
        cleaned = sv.speakable_text("Done.\n```py\nprint(1)\n```\nSee [the docs](https://x.y/z) and https://a.b/c now.")
        self.assertNotIn("print", cleaned)
        self.assertNotIn("http", cleaned)
        self.assertIn("the docs", cleaned)
        long = sv.speakable_text("word " * 5000)
        self.assertLessEqual(len(long), sv.MAX_TEXT + 10)


class WiringTests(unittest.TestCase):
    def test_the_shipped_row(self):
        rows = {r["id"]: r for r in tomllib.loads((HUB / "handlers.toml").read_text())["handler"]}
        row = rows["seat-voice"]
        self.assertEqual((row["mode"], row["on"], row["clis"], row["enabled"]), ("async", ["turn_completed"], ["claude"], True))
        self.assertTrue(row["command"][1].endswith("concerns.py"))
        self.assertEqual(row["command"][-1], "seat-voice")

    def test_dispatch_skips_other_clis(self):
        import concerns
        old = os.environ.get("BB_HOOK_CLI")
        os.environ["BB_HOOK_CLI"] = "codex"
        try:
            self.assertEqual(concerns.dispatch("seat-voice", {})["_hook_hub"]["reason"], "not_claude")
        finally:
            if old is None:
                os.environ.pop("BB_HOOK_CLI")
            else:
                os.environ["BB_HOOK_CLI"] = old

    def test_the_handler_process_returns_at_once_and_the_detached_worker_outlives_it(self):
        env = Env(self)
        env.vars["SEAT_VOICE_DEBOUNCE_S"] = "0.6"
        stdin = json.dumps(env.payload())
        # Both processes read the real clock, so a run at night was skipped for quiet hours: give them a New York
        # where it is noon now.
        zones = Path(env.vars["SEAT_VOICE_STATE_DIR"]) / "zoneinfo" / "America"
        zones.mkdir(parents=True)
        east = 12 - datetime.now(timezone.utc).hour
        (zones / "New_York").write_bytes(Path(f"/usr/share/zoneinfo/Etc/GMT{-east:+d}").read_bytes())
        child_env = {**env.vars, "PYTHONTZPATH": str(zones.parent), "BB_HOOK_CLI": "claude", "BB_HOOK_NATIVE": "Stop", "BB_HOOK_ROLE": "turn_completed", "HOME": str(Path.home())}
        started = time.monotonic()
        # The hub reads the handler's stdout pipe to EOF: a worker that kept it open would stall this call for the whole debounce.
        run = subprocess.run([sys.executable, str(HUB / "concerns.py"), "seat-voice"], input=stdin, capture_output=True, text=True,
                             env=child_env, cwd=str(env.project), timeout=20)
        elapsed = time.monotonic() - started
        self.assertEqual(json.loads(run.stdout)["_hook_hub"]["status"], "succeeded", run.stdout + run.stderr)
        self.assertLess(elapsed, 0.55, "handler waited for its worker")
        self.assertEqual(env.calls("earshot"), [], "nothing spoken yet: the debounce is still running")
        for _ in range(100):
            if env.calls("earshot"):
                break
            time.sleep(0.1)
        self.assertEqual(env.calls("earshot"), ["say --seat auto --summarize --voice daddy-pig --slug seat-flume-pm -"])


if __name__ == "__main__":
    unittest.main()
