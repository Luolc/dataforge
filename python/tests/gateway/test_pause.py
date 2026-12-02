"""Pauses and session slots, against a fake gateway and a fake launcher.

Invariant 27: a 429 or a quota refusal of a channel holds that channel's calls
only, an upstream 429 the gateway passed on as long as the backoff alone says
until `UPSTREAM_429S` came, the pause stops for good as `Backoff` and
`REFUSALS` say, and `sessions` caps each channel's proxies; the pause, its stop
and the slots are those of every process of the machine, and a killed
process's slot is given back.
"""

import contextlib
import fcntl
from http.server import BaseHTTPRequestHandler
import itertools
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import cast

import pytest

from dataforge import cli, stopping
from dataforge.curation.actions import Limits
from dataforge.gateway import (
  Backoff,
  Channel,
  hooks,
  Pause,
  pause,
  pausing,
  proxy,
  QuotaError,
  serve,
  session,
  sessions,
  trial_setup,
)
from dataforge.gateway.session import NoSessionError
from dataforge.leases import Lease
from tests.gateway.fakes import (
  call,
  executable,
  Launcher,
  QUOTA,
  serving,
  upstream,
  wait_for,
)
from tests.processes import holding, kill

NO_SESSION = " ".join(
  [
    "redcoast-client: no session from the gateway: session socket unavailable:",
    'Post "http://session/sessions": context deadline exceeded',
    "(Client.Timeout exceeded while awaiting headers)",
  ]
)
ROUTE = {
  Channel.CLAUDE: "/v1/messages",
  Channel.CODEX: "/backend-api/codex/responses",
}


def limited(first: int, times: list[float] | None = None):
  # Answers the first `first` requests with 429 and the rest with a reply,
  # and notes when each came in `times`.
  def respond(handler: BaseHTTPRequestHandler, n: int) -> None:
    if times is not None:
      times.append(time.monotonic())
    status, body = (429, b"") if n <= first else (200, b"one")
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    _ = handler.wfile.write(body)

  return respond


def test_a_429_holds_the_calls_of_its_channel_only(socket_dir: Path):
  claude, codex = socket_dir / "claude.sock", socket_dir / "codex.sock"
  times: dict[str, float] = {}

  def timed(name: str, path: Path, url: str) -> None:
    assert call(path, url) == (200, b"one")
    times[name] = time.monotonic()

  with (
    upstream(limited(1)) as (base, seen),
    pausing(Backoff(start_s=1.0)) as pauses,
    proxy.make_server(
      Channel.CLAUDE, claude, base, "t", pause=pauses[Channel.CLAUDE]
    ) as a,
    proxy.make_server(
      Channel.CODEX, codex, base, "t", pause=pauses[Channel.CODEX]
    ) as b,
  ):
    _ = serving(a), serving(b)
    start = time.monotonic()
    first = threading.Thread(
      target=timed, args=("first", claude, ROUTE[Channel.CLAUDE])
    )
    first.start()
    deadline = time.monotonic() + 10
    while not seen.requests and time.monotonic() < deadline:
      time.sleep(0.01)
    timed("codex", codex, ROUTE[Channel.CODEX])
    timed("claude", claude, ROUTE[Channel.CLAUDE])
    first.join()
    a.shutdown()
    b.shutdown()
  assert times["codex"] - start < 0.8
  assert times["claude"] - start >= 0.9
  assert times["first"] - start >= 0.9


def test_a_429_pauses_and_the_call_gets_the_later_answer(socket_dir: Path):
  path = socket_dir / "model.sock"
  times: list[float] = []
  with (
    upstream(limited(2, times)) as (base, _),
    pausing(Backoff(start_s=0.2, max_s=0.3)) as pauses,
    proxy.make_server(
      Channel.CLAUDE, path, base, "t", pause=pauses[Channel.CLAUDE]
    ) as server,
  ):
    _ = serving(server)
    assert call(path, "/v1/messages") == (200, b"one")
    server.shutdown()
  first, second, third = times
  assert second - first >= 0.2
  assert third - second >= 0.3


def test_a_429_past_the_limit_reaches_the_caller_and_stops_the_pause(
  socket_dir: Path,
):
  path = socket_dir / "model.sock"
  backoff = Backoff(start_s=0.1, max_s=0.1, limit_s=0.25)
  with (
    upstream(limited(10)) as (base, seen),
    pausing(backoff) as pauses,
    proxy.make_server(
      Channel.CODEX, path, base, "t", pause=pauses[Channel.CODEX]
    ) as server,
  ):
    _ = serving(server)
    assert call(path, ROUTE[Channel.CODEX]) == (429, b"")
    server.shutdown()
    why = pauses[Channel.CODEX].stopped()
    assert why is not None and "past the limit" in why
    assert pauses[Channel.CLAUDE].stopped() is None
  # Pauses of 0.1 s fit at most three 429s into 0.25 s, the fourth is passed
  # on; a slow runner fits fewer.
  assert 2 <= len(seen.requests) <= 4


# The 429 the gateway sends itself when no account can serve the call, as
# redcoast's `localRateLimit` writes it, and an account's 429 in the same shape
# that the gateway passed on from the upstream.
GATEWAYS_429 = json.dumps(
  {
    "error": {
      "message": (
        "redcoast: local gateway quota exhausted, every account is over its"
        " hard threshold, earliest reset 2030-01-01T00:00:00Z"
      ),
      "type": "rate_limit_error",
    },
    "type": "error",
  }
).encode()
UPSTREAM_429 = json.dumps(
  {
    "type": "error",
    "error": {"type": "rate_limit_error", "message": "Rate limited."},
  }
).encode()


def answers_429(body: bytes, retry_after: str | None = None):
  # Answers the first request with a 429 of `body` and the rest with a reply.
  def respond(handler: BaseHTTPRequestHandler, n: int) -> None:
    status, data = (429, body) if n == 1 else (200, b"one")
    handler.send_response(status)
    if n == 1 and retry_after is not None:
      handler.send_header("Retry-After", retry_after)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    _ = handler.wfile.write(data)

  return respond


@pytest.mark.parametrize(
  ("body", "pause_s"),
  [
    (UPSTREAM_429, 60.0),
    (GATEWAYS_429, 7200.0),
    # The proxy reads only `LIMIT_READ` of the body, all of it spaces here.
    (b" " * 2**16 + GATEWAYS_429, 60.0),
  ],
  ids=["upstream", "gateway", "gateway-past-the-read"],
)
def test_only_the_gateways_own_429_pauses_as_long_as_its_retry_after(
  socket_dir: Path, body: bytes, pause_s: float
):
  path = socket_dir / "model.sock"
  got: list[tuple[int, bytes]] = []
  with (
    upstream(answers_429(body, "7200")) as (base, seen),
    pausing(Backoff()) as pauses,
    proxy.make_server(
      Channel.CLAUDE, path, base, "t", pause=pauses[Channel.CLAUDE]
    ) as server,
  ):
    _ = serving(server)
    caller = threading.Thread(
      target=lambda: got.append(call(path, ROUTE[Channel.CLAUDE]))
    )
    caller.start()
    found = pauses[Channel.CLAUDE]
    assert wait_for(lambda: found.remaining() > 0)
    assert pause_s - 5 < found.remaining() <= pause_s
    # Lifted, the pause lets the call go again, and it gets the reply.
    assert found.lift("test")
    caller.join(timeout=10)
    server.shutdown()
  assert got == [(200, b"one")]
  assert len(seen.requests) == 2


# The long body goes past the part of it the proxy reads to tell whose it is.
@pytest.mark.parametrize(
  "body", [GATEWAYS_429, b"x" * 2**17], ids=["json", "long"]
)
def test_a_429_passed_on_reaches_the_caller_whole(
  socket_dir: Path, body: bytes
):
  path = socket_dir / "model.sock"
  backoff = Backoff(start_s=0.1, max_s=0.1, limit_s=0.05)
  with (
    upstream(answers_429(body, "7200")) as (base, _),
    pausing(backoff) as pauses,
    proxy.make_server(
      Channel.CLAUDE, path, base, "t", pause=pauses[Channel.CLAUDE]
    ) as server,
  ):
    _ = serving(server)
    assert call(path, ROUTE[Channel.CLAUDE]) == (429, body)
    server.shutdown()
    assert pauses[Channel.CLAUDE].stopped() is not None


def test_upstream_429s_that_keep_coming_pause_as_long_as_retry_after_asks(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  # With the default backoff, the fifth pause is as long as it gets; from the
  # third upstream 429 after a pause that long, the pause is as long as the
  # 429's `Retry-After` asks. An answer ends the run, and the count with it.
  clock = [5.0e9]
  monkeypatch.setattr(time, "time", lambda: clock[0])
  found = Pause.create(tmp_path / "pause.json", Backoff())
  pauses: list[float] = []
  for _ in range(9):
    assert found.limited(7200, upstream=True)
    pauses.append(found.remaining())
    clock[0] += pauses[-1]
  assert pauses == [60, 120, 240, 480, 900, 900, 900, 7200, 7200]
  found.answered()
  assert found.limited(7200, upstream=True)
  assert found.remaining() == 60


def test_a_quota_refusal_pauses_and_the_proxy_starts_once_it_is_over(
  launcher: Launcher, socket_dir: Path, capfd: pytest.CaptureFixture[str]
):
  launcher.write("http://127.0.0.1:9", refuse=1)
  with pausing(Backoff(start_s=0.5)) as pauses:
    with serve(Channel.CODEX, socket_dir / "model.sock"):
      pass
    assert pauses[Channel.CODEX].paused() == 0.5
    assert pauses[Channel.CODEX].stopped() is None
    assert pauses[Channel.CLAUDE].paused() == 0
  first, second = (cast(float, launch["at"]) for launch in launcher.launches())
  assert second - first >= 0.5
  assert QUOTA in capfd.readouterr().err


def test_a_quota_refusal_outside_pausing_fails_the_trials_setup(
  launcher: Launcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  monkeypatch.setattr(hooks, "own_dir", lambda: tmp_path / "own")
  launcher.write("http://127.0.0.1:9", refuse=1)
  setup = trial_setup(clients={"claude-code": executable(tmp_path)})
  agent = {"import_path": "dataforge.gateway.harbor:ClaudeCode"}
  with (
    pytest.raises(QuotaError, match=QUOTA),
    setup(tmp_path, agent, Limits(memory_gb=1), tmp_path),
  ):
    pass
  assert len(launcher.launches()) == 1


@pytest.mark.parametrize(
  ("line", "code"),
  [
    ("redcoast: machine m is at its limit of 16 sessions", 3),
    (QUOTA, 1),
    ("redcoast-client: no session", 3),
    (NO_SESSION, 1),
    # A newer launcher's line before it tries again itself, and its exit on a
    # signal that came before its client started.
    ("redcoast-client: read session response: EOF; trying again in 1.4s", 3),
    ("redcoast-client: terminated received before claude started", 143),
  ],
)
def test_other_failures_of_the_launcher_are_errors(
  launcher: Launcher, socket_dir: Path, line: str, code: int
):
  launcher.write("http://127.0.0.1:9", refuse=1, line=line, code=code)
  with pausing(Backoff(start_s=0.5)) as pauses:
    with (
      pytest.raises(
        RuntimeError, match=f"model proxy exited with {code}$"
      ) as raised,
      serve(Channel.CLAUDE, socket_dir / "model.sock"),
    ):
      pass
    assert pauses[Channel.CLAUDE].remaining() <= 0
  assert not isinstance(raised.value, NoSessionError)
  assert len(launcher.launches()) == 1


@pytest.mark.parametrize(
  ("limit_s", "why"),
  [
    # The first refusal pauses; three more, each once a pause is over, stop it.
    (None, "refused 3 sessions in a row"),
    (0.15, "past the limit of 0s"),
  ],
)
def test_a_quota_that_does_not_come_back_stops_the_pause_for_good(
  launcher: Launcher, socket_dir: Path, limit_s: float | None, why: str
):
  launcher.write("http://127.0.0.1:9", refuse=99)
  backoff = Backoff(start_s=0.1, max_s=0.1, limit_s=limit_s)
  with pausing(backoff) as pauses:
    with (
      pytest.raises(QuotaError, match=why) as raised,
      serve(Channel.CLAUDE, socket_dir / "model.sock"),
    ):
      pass
    assert QUOTA in str(raised.value)
    assert pauses[Channel.CLAUDE].stopped() == str(raised.value)
    launches = len(launcher.launches())
    assert launches == 4 if limit_s is None else launches >= 2
    # Once stopped, no proxy of the channel starts.
    with (
      pytest.raises(QuotaError, match=why),
      serve(Channel.CLAUDE, socket_dir / "model.sock"),
    ):
      pass
    assert len(launcher.launches()) == launches


@pytest.mark.parametrize(
  ("cut_s", "pause_s", "cut"),
  [
    (0.2, 1.0, True),
    # Paused less than the cut.
    (10.0, 1.0, False),
    # The pause was over when the block ended.
    (0.05, 0.1, False),
  ],
)
@pytest.mark.usefixtures("launcher")
def test_a_block_that_ends_in_a_long_pause_is_cut(
  socket_dir: Path,
  monkeypatch: pytest.MonkeyPatch,
  cut_s: float,
  pause_s: float,
  cut: bool,
):
  monkeypatch.setattr(pause, "CUT_S", cut_s)
  with (
    pausing(Backoff(start_s=0.01)) as pauses,
    pytest.raises(QuotaError, match="paused")
    if cut
    else contextlib.nullcontext(),
    serve(Channel.CLAUDE, socket_dir / "model.sock"),
  ):
    assert pauses[Channel.CLAUDE].limited(retry_after_s=pause_s)
    time.sleep(0.3)


RECOVERY = "2026-10-20T07:00:00Z"
AT_RECOVERY = 1792479600.0


@pytest.mark.parametrize(
  ("line", "now", "pause_s"),
  [
    (f"{QUOTA}, earliest recovery {RECOVERY}", AT_RECOVERY - 3146, 3146),
    (QUOTA, AT_RECOVERY - 3146, 60),
    # A recovery that has passed: the backoff's pause.
    (f"{QUOTA}, earliest recovery {RECOVERY}", AT_RECOVERY + 5, 60),
  ],
)
def test_a_refusal_pauses_until_its_recovery_else_by_the_backoff(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  line: str,
  now: float,
  pause_s: float,
):
  monkeypatch.setattr(time, "time", lambda: now)
  found = Pause.create(tmp_path / "pause.json", Backoff())
  assert found.refused(line)
  assert found.remaining() == pause_s


def test_a_refusal_during_a_pause_makes_it_last_until_its_recovery(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  monkeypatch.setattr(time, "time", lambda: AT_RECOVERY - 3146)
  found = Pause.create(tmp_path / "pause.json", Backoff())
  assert found.limited()
  assert found.remaining() == 60
  assert found.refused(f"{QUOTA}, earliest recovery {RECOVERY}")
  assert found.remaining() == 3146
  # Joining a pause is no refusal once a pause was over.
  assert json.loads(found.path.read_text())["refusals"] == 0


def test_a_pause_that_would_pass_the_limit_stops_at_once(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  monkeypatch.setattr(time, "time", lambda: AT_RECOVERY - 3146)
  found = Pause.create(tmp_path / "pause.json", Backoff(limit_s=1800))
  assert not found.refused(f"{QUOTA}, earliest recovery {RECOVERY}")
  why = found.stopped()
  assert why is not None and "past the limit of 1800s" in why
  assert found.remaining() == 0


@pytest.mark.parametrize(
  ("gap_s", "pause_s"), [(10, 120), (2 * pause.LAPSE_S, 60)]
)
def test_a_run_no_call_went_on_with_for_lapse_s_is_over(
  monkeypatch: pytest.MonkeyPatch, gap_s: float, pause_s: float
):
  # A 429 `gap_s` after the last pause ended goes on with its run, or, past
  # `LAPSE_S`, as after a process that left the run ended, starts a new one,
  # though the old run's start is past `limit_s`.
  clock = [1_000_000.0]
  monkeypatch.setattr(time, "time", lambda: clock[0])
  backoff = Backoff(start_s=60, max_s=900, limit_s=2 * pause.LAPSE_S)
  with pausing(backoff) as pauses:
    assert pauses[Channel.CLAUDE].limited()
  clock[0] += 60 + gap_s
  with pausing(backoff) as pauses:
    assert pauses[Channel.CLAUDE].limited()
    assert pauses[Channel.CLAUDE].remaining() == pause_s


@pytest.mark.parametrize("capped", [True, False])
@pytest.mark.usefixtures("launcher")
def test_at_most_limit_proxies_of_each_channel_run_at_once(
  socket_dir: Path, capped: bool
):
  # Inside `sessions(1)`, a second proxy of a channel starts only once the
  # first ended, and one of the other channel starts at once; outside, all
  # listen at once.
  up = {"second": threading.Event(), "other": threading.Event()}

  def start(name: str, channel: Channel) -> None:
    with serve(channel, socket_dir / name / "model.sock"):
      up[name].set()

  with sessions(1) if capped else contextlib.nullcontext():
    with serve(Channel.CLAUDE, socket_dir / "first" / "model.sock"):
      threads = [
        threading.Thread(target=start, args=("second", Channel.CLAUDE)),
        threading.Thread(target=start, args=("other", Channel.CODEX)),
      ]
      for thread in threads:
        thread.start()
      assert up["other"].wait(10)
      both = up["second"].wait(2 if capped else 10)
    for thread in threads:
      thread.join(20)
  assert both is not capped
  assert up["second"].is_set()


SLOT = """
import sys
from dataforge.gateway import Channel, sessions
from dataforge.gateway.pause import slots
with sessions(int(sys.argv[1])):
  slot = slots(Channel.CLAUDE).take()
  print("held", flush=True)
  sys.stdin.read()
"""


def test_sessions_count_every_processs_until_it_is_killed():
  # Two other processes hold both slots of `CLAUDE`; this one gets one once
  # one of them is killed, and one of `CODEX` at once.
  taken = threading.Event()
  with holding(SLOT, "2") as first, holding(SLOT, "2"), sessions(2):
    claude, codex = pause.slots(Channel.CLAUDE), pause.slots(Channel.CODEX)
    assert claude is not None and codex is not None
    codex.take().release()
    got: list[Lease] = []
    thread = threading.Thread(
      target=lambda: (got.append(claude.take()), taken.set()), daemon=True
    )
    thread.start()
    assert not taken.wait(1)
    kill(first)
    assert taken.wait(10)
    got[0].release()


@pytest.mark.parametrize(
  "line",
  [
    NO_SESSION,
    # Only the start of the line counts, not the launcher's error after it.
    "redcoast-client: no session from the gateway: another error",
  ],
)
@pytest.mark.parametrize(("refuse", "listens"), [(2, True), (3, False)])
def test_a_launcher_that_got_no_session_starts_again_at_most_twice(
  launcher: Launcher,
  socket_dir: Path,
  monkeypatch: pytest.MonkeyPatch,
  line: str,
  refuse: int,
  listens: bool,
):
  monkeypatch.setattr(session, "NO_SESSION_REST_S", (0.2, 0.2))
  launcher.write("http://127.0.0.1:9", refuse=refuse, line=line)
  with (
    contextlib.nullcontext()
    if listens
    else pytest.raises(NoSessionError, match=r"model proxy exited with 3$"),
    serve(Channel.CLAUDE, socket_dir / "model.sock"),
  ):
    pass
  times = [cast(float, launch["at"]) for launch in launcher.launches()]
  assert len(times) == 3
  assert all(later - at >= 0.2 for at, later in itertools.pairwise(times))


def test_a_rest_before_starting_again_ends_once_the_stop_of_its_call_is_set(
  launcher: Launcher, socket_dir: Path, monkeypatch: pytest.MonkeyPatch
):
  monkeypatch.setattr(session, "NO_SESSION_REST_S", (60.0, 60.0))
  launcher.write("http://127.0.0.1:9", refuse=1, line=NO_SESSION)
  stop = stopping.Stop()

  def run() -> None:
    with serve(Channel.CLAUDE, socket_dir / "model.sock"):
      pass

  timer = threading.Timer(2, stop.set)
  timer.start()
  started = time.monotonic()
  with pytest.raises(stopping.Stopped):
    stopping.under(stop, run)()
  assert time.monotonic() - started < 15
  assert len(launcher.launches()) == 1


ISSUING = """
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from dataforge.gateway import Channel, serve, session, sessions
session.LAUNCHER, session.CONFIG_DIR = Path(sys.argv[1]), Path(sys.argv[2])
def start(n):
  with serve(Channel.CLAUDE, Path(sys.argv[3]) / str(n) / "model.sock"):
    pass
with sessions(100, issuing=2):
  print("held", flush=True)
  sys.stdin.readline()
  with ThreadPoolExecutor() as pool:
    list(pool.map(start, range(2)))
"""


def test_at_most_issuing_launchers_of_the_machine_get_a_session_at_once(
  launcher: Launcher, socket_dir: Path
):
  # This process and another start two proxies each at once; inside
  # `sessions(issuing=2)`, two launchers of the four ask for their session at
  # a time, and every proxy listens, each from its first launch.
  launcher.write("http://127.0.0.1:9", issue=1)
  config = launcher.root / "config"
  args = [str(launcher.path), str(config), str(socket_dir / "other")]

  up: list[int] = []

  def start(n: int) -> None:
    with serve(Channel.CLAUDE, socket_dir / str(n) / "model.sock"):
      up.append(n)

  # Daemon threads, joined with a timeout, so that a slot never given back
  # fails the test instead of hanging it.
  threads = [
    threading.Thread(target=start, args=(n,), daemon=True) for n in range(2)
  ]
  with sessions(100, issuing=2), holding(ISSUING, *args) as other:
    assert other.stdin is not None
    _ = other.stdin.write("go\n")
    other.stdin.flush()
    for thread in threads:
      thread.start()
    for thread in threads:
      thread.join(30)
    other.stdin.close()
    assert other.wait(60) == 0
  assert sorted(up) == [0, 1]
  assert len(launcher.launches()) == 4
  assert launcher.issuing_at_most() == 2


def test_a_start_that_raised_gives_its_issuing_slot_back(
  launcher: Launcher, socket_dir: Path
):
  launcher.write("http://127.0.0.1:9", issue=5)
  with sessions(100, issuing=1):
    with (
      pytest.raises(RuntimeError, match="not listening"),
      serve(Channel.CLAUDE, socket_dir / "model.sock", timeout=1),
    ):
      pass
    slots = pause.issuing_slots(Channel.CLAUDE)
    assert slots is not None
    assert slots.leases.held() == []


@pytest.mark.usefixtures("launcher")
def test_a_session_held_takes_no_slot_of_those_being_issued(socket_dir: Path):
  up = threading.Event()

  def start() -> None:
    with serve(Channel.CLAUDE, socket_dir / "second" / "model.sock"):
      up.set()

  with (
    sessions(100, issuing=1),
    serve(Channel.CLAUDE, socket_dir / "first" / "model.sock"),
  ):
    thread = threading.Thread(target=start, daemon=True)
    thread.start()
    assert up.wait(10)
  thread.join(20)


LIMITED = """
import sys
from dataforge.gateway import Backoff, Channel, pausing
backoff = Backoff(start_s=float(sys.argv[1]), limit_s=float(sys.argv[2]))
with pausing(backoff) as pauses:
  pauses[Channel.CLAUDE].limited()
"""


def got_429(start_s: float, limit_s: float) -> None:
  # Another process inside `pausing` gets a 429 of `CLAUDE` and ends.
  args = [sys.executable, "-c", LIMITED, str(start_s), str(limit_s)]
  _ = subprocess.run(args, check=True, timeout=60)


def test_a_pause_another_process_began_holds_this_ones_calls():
  with pausing(Backoff()) as pauses:
    got_429(60, 600)
    assert pauses[Channel.CLAUDE].remaining() > 50
    assert pauses[Channel.CODEX].remaining() <= 0


def test_a_wait_for_a_pause_ends_once_the_stop_of_its_call_is_set():
  stop = stopping.Stop()
  with pausing(Backoff()) as pauses:
    got_429(60, 600)
    timer = threading.Timer(0.3, stop.set)
    timer.start()
    started = time.monotonic()
    with pytest.raises(stopping.Stopped):
      _ = stopping.under(stop, pauses[Channel.CLAUDE].wait)()
    assert time.monotonic() - started < 5


def test_a_stop_holds_for_every_process_until_it_is_cleared():
  # The other process's first pause would pass the limit, so it stops.
  got_429(60, 30)
  with pausing(Backoff()) as pauses:
    assert pauses[Channel.CLAUDE].stopped() is not None
    assert pauses[Channel.CODEX].stopped() is None
  with pausing(Backoff(), clear=True) as pauses:
    assert pauses[Channel.CLAUDE].stopped() is None
    assert pauses[Channel.CLAUDE].remaining() <= 0


def test_a_pause_file_removed_by_hand_holds_no_pause(tmp_path: Path):
  # Regression: a `wait` under way raised FileNotFoundError, ending the process.
  found = Pause.create(tmp_path / "pause.json", Backoff(start_s=30))
  assert found.limited()
  done = threading.Event()

  def waiting() -> None:
    _ = found.wait()
    done.set()

  thread = threading.Thread(target=waiting)
  thread.start()
  time.sleep(0.3)
  found.path.unlink()
  thread.join(timeout=5)
  assert done.is_set()
  assert found.remaining() <= 0
  assert found.wait()
  assert not found.path.exists()


def test_lift_ends_the_pause_keeping_the_backoff_and_who_lifted_it(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  backoff = Backoff(start_s=60, max_s=500, factor=3, limit_s=900)
  clock = [5.0e9]
  monkeypatch.setattr(time, "time", lambda: clock[0])
  found = Pause.create(tmp_path / "pause.json", backoff)
  assert found.limited()
  assert found.remaining() == 60
  clock[0] += 10
  assert found.lift("alice@host")
  assert found.remaining() == 0
  state = cast(dict[str, object], json.loads(found.path.read_text()))
  assert state["lifted"] == {"by": "alice@host", "at": 5.0e9 + 10}
  assert state["backoff"] == {
    "start_s": 60,
    "max_s": 500,
    "factor": 3,
    "limit_s": 900,
  }
  assert state["stopped"] is None


def test_lift_reads_a_file_with_no_lifted_key(tmp_path: Path):
  found = Pause.create(tmp_path / "pause.json", Backoff())
  state = cast(dict[str, object], json.loads(found.path.read_text()))
  assert "lifted" not in state
  assert found.limited()
  assert found.lift("a@b")
  assert found.remaining() <= 0


def test_lift_records_nothing_when_no_pause_is_under_way(tmp_path: Path):
  found = Pause.create(tmp_path / "pause.json", Backoff())
  assert not found.lift("a@b")
  assert "lifted" not in json.loads(found.path.read_text())


def test_lift_leaves_a_missing_file_missing(tmp_path: Path):
  found = Pause(tmp_path / "pause.json")
  assert not found.lift("a@b")
  assert not found.path.exists()


def test_lift_waits_for_the_lock_of_the_file(tmp_path: Path):
  found = Pause.create(tmp_path / "pause.json", Backoff())
  assert found.limited()
  lock = found.path.with_name("pause.json.lock")
  done = threading.Event()
  with lock.open("a") as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    thread = threading.Thread(target=lambda: (found.lift("a@b"), done.set()))
    thread.start()
    assert not done.wait(0.5)
    assert json.loads(found.path.read_text())["until"] > time.time()
  thread.join(timeout=5)
  assert done.is_set()
  assert json.loads(found.path.read_text())["lifted"]["by"] == "a@b"


def test_the_gateway_pause_commands_show_and_clear(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  capsys: pytest.CaptureFixture[str],
):
  monkeypatch.setenv("DATAFORGE_STATE_DIR", str(tmp_path))
  assert cli.main(["gateway", "pause", "show", "--channel", "CLAUDE"]) == 0
  assert capsys.readouterr().out == "CLAUDE: no pause\n"
  (tmp_path / "pause").mkdir()
  found = Pause.create(tmp_path / "pause" / "CLAUDE.json", Backoff())
  assert found.limited()
  assert cli.main(["gateway", "pause", "show", "--channel", "CLAUDE"]) == 0
  out = capsys.readouterr().out
  assert "cause 429" in out
  assert "remaining 59s" in out or "remaining 60s" in out
  assert cli.main(["gateway", "pause", "clear", "--channel", "CLAUDE"]) == 0
  assert capsys.readouterr().out == "CLAUDE: cleared\n"
  assert found.remaining() <= 0
  assert cli.main(["gateway", "pause", "show", "--channel", "CLAUDE"]) == 0
  assert "lifted by" in capsys.readouterr().out
  assert cli.main(["gateway", "pause", "show", "--channel", "NOPE"]) == 2
