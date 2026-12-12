"""Network health checks for agent servers over Tailscale (plain HTTP).

Tailscale's MagicDNS resolves hostnames and the tailnet encrypts the
connection, so we use plain HTTP on the agent port. This module classifies
connection failures so the CLI can give actionable diagnostics rather than
a generic "offline".
"""

from __future__ import annotations

import json
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Iterable

import httpx

from coord.models import Machine

AGENT_PORT = 7433
DEFAULT_TIMEOUT = 3.0

# Status categories — keep these stable; downstream code may key off them.
ONLINE = "online"
OFFLINE = "offline"
TIMEOUT = "timeout"
DNS_ERROR = "dns_error"
HTTP_ERROR = "http_error"
RATE_LIMITED = "rate_limited"
UNKNOWN = "unknown"


@dataclass
class MachineStatus:
    machine: Machine
    state: str
    reason: str = ""
    latency_ms: float | None = None
    health: dict | None = None
    # #3340: was this verdict reached only after `check_machine` retried a
    # `ReadTimeout` once? A reader that only cares about the final verdict
    # can ignore this; one that's trying to characterize *how* flaky a host
    # is (e.g. deciding whether to raise its `health_timeout`) needs it —
    # `latency_ms`/`state` alone can't distinguish "answered promptly" from
    # "answered promptly on the second try".
    retried: bool = False

    @property
    def is_online(self) -> bool:
        return self.state == ONLINE


def classify_error(exc: Exception) -> tuple[str, str]:
    """Map an httpx/network exception to a (state, reason) pair."""
    if isinstance(exc, httpx.ConnectTimeout) or isinstance(exc, httpx.ReadTimeout):
        return TIMEOUT, "timed out"
    if isinstance(exc, httpx.ConnectError):
        msg = str(exc).lower()
        if "name or service not known" in msg or "nodename nor servname" in msg or "getaddrinfo" in msg:
            return DNS_ERROR, "hostname not resolvable (Tailscale up?)"
        if "connection refused" in msg:
            return OFFLINE, "connection refused (agent not running?)"
        return OFFLINE, f"connection failed ({exc})"
    if isinstance(exc, socket.gaierror):
        return DNS_ERROR, "hostname not resolvable (Tailscale up?)"
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        return RATE_LIMITED, "rate limited (429 Too Many Requests)"
    if isinstance(exc, httpx.HTTPError):
        return HTTP_ERROR, f"http error: {exc}"
    return UNKNOWN, f"{type(exc).__name__}: {exc}"


def is_retryable(state: str) -> bool:
    """Whether a classified error state should trigger a retry."""
    return state in (TIMEOUT, RATE_LIMITED, HTTP_ERROR)


def check_machine(
    machine: Machine, timeout: float = DEFAULT_TIMEOUT, *, retry_on_slow_reply: bool = True
) -> MachineStatus:
    """Ping `machine`'s /health endpoint and classify the result.

    #3340: two independent adjustments on top of a plain GET, both aimed at
    the same failure mode — a perfectly reachable agent reading as
    "unreachable" because it happened to answer slowly, not because it
    didn't answer at all:

    - **Per-machine floor.** `machine.health_timeout`, when set, raises the
      effective timeout for *this* machine — never lowers it below what the
      caller asked for (`max()`, not a straight override), so a caller that
      already requested something longer for its own reasons isn't capped
      down by a machine's floor. `DEFAULT_TIMEOUT` itself is untouched —
      every machine without an explicit `health_timeout` behaves exactly as
      before.
    - **One retry on a slow-but-connected reply.** `httpx.ReadTimeout` means
      the TCP connect already succeeded — the agent is there, it just hadn't
      finished answering within budget. That is materially weaker evidence
      of "down" than a `ConnectTimeout`/`ConnectError` (which gets no
      retry): on this codebase's own agents, `/health` computes several
      TTL-cached sections (`AgentServer.health()`), and an abandoned
      cold-cache computation from the first attempt keeps running server-side
      even after the client gives up waiting — so an immediate second GET
      often lands on an already-warm cache. One retry only: a genuinely wedged
      agent still ends up reporting TIMEOUT, just after one extra round trip
      instead of none.
    """
    url = f"http://{machine.host}:{AGENT_PORT}/health"
    effective_timeout = (
        max(timeout, machine.health_timeout)
        if getattr(machine, "health_timeout", None)
        else timeout
    )
    attempts_left = 2 if retry_on_slow_reply else 1
    retried = False
    while True:
        start = time.perf_counter()
        try:
            resp = httpx.get(url, timeout=effective_timeout)
        except httpx.ReadTimeout as e:
            attempts_left -= 1
            if attempts_left > 0:
                retried = True
                continue
            state, reason = classify_error(e)
            return MachineStatus(machine=machine, state=state, reason=reason, retried=retried)
        except Exception as e:  # noqa: BLE001 — we classify all other network errors
            state, reason = classify_error(e)
            return MachineStatus(machine=machine, state=state, reason=reason, retried=retried)
        break

    latency_ms = (time.perf_counter() - start) * 1000.0
    if resp.status_code != 200:
        return MachineStatus(
            machine=machine,
            state=HTTP_ERROR,
            reason=f"HTTP {resp.status_code}",
            latency_ms=latency_ms,
            retried=retried,
        )
    try:
        health = resp.json()
    except ValueError:
        return MachineStatus(
            machine=machine,
            state=HTTP_ERROR,
            reason="invalid JSON from /health",
            latency_ms=latency_ms,
            retried=retried,
        )
    return MachineStatus(
        machine=machine,
        state=ONLINE,
        reason="",
        latency_ms=latency_ms,
        health=health,
        retried=retried,
    )


def check_all(
    machines: Iterable[Machine],
    timeout: float = DEFAULT_TIMEOUT,
    max_workers: int | None = None,
) -> list[MachineStatus]:
    """Health-check every machine concurrently. Preserves input order."""
    machines = list(machines)
    if not machines:
        return []
    workers = max_workers or min(8, len(machines))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda m: check_machine(m, timeout=timeout), machines))


# #2912: `coord doctor` checks reachability by resolving `host:` and hitting
# it — but never checks whether `host:` resolves to the RIGHT thing. A LAN
# DHCP/DNS entry that happens to share a name with a tailnet node (e.g. a
# WSL2 box named `dell64` whose Windows host also registers `dell64.lan`)
# shadows MagicDNS in the resolver order: `tailscale ping <name>` succeeds
# (it talks to tailscaled directly, not the resolver) while plain HTTP by
# name times out against the wrong LAN device — indistinguishable from a
# dead agent, a firewall, or a crashed unit. The two helpers below let
# `coord doctor` name that specific cause instead.


def tailscale_ip_map(timeout: float = 5.0) -> dict[str, tuple[str, str]] | None:
    """Map each tailnet node's short hostname (lowercased) to its
    ``(tailnet_ipv4, magicdns_fqdn)``, read from the LOCAL machine's own
    ``tailscale status --json`` — i.e. what THIS box's tailscaled believes,
    which is what its own DNS resolver should agree with.

    Returns ``None`` when the ``tailscale`` CLI is missing, not logged in,
    or anything else goes wrong. This check is best-effort and must fail
    soft: a probe that cannot tell tailnet truth from LAN truth must stay
    silent rather than fabricate a mismatch.
    """
    try:
        result = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None

    nodes = list((data.get("Peer") or {}).values())
    self_node = data.get("Self")
    if self_node:
        nodes.append(self_node)

    out: dict[str, tuple[str, str]] = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        host_name = (node.get("HostName") or "").strip().lower()
        if not host_name:
            continue
        ipv4 = next(
            (ip for ip in (node.get("TailscaleIPs") or []) if ":" not in ip), None
        )
        if not ipv4:
            continue
        dns_name = (node.get("DNSName") or "").rstrip(".")
        out[host_name] = (ipv4, dns_name)
    return out


def resolve_host_ip(host: str, timeout: float = 5.0) -> str | None:
    """Resolve *host* via normal system DNS/hosts resolution — the same
    resolution path plain HTTP-by-name takes. ``None`` on any failure."""
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout)
    try:
        return socket.gethostbyname(host)
    except OSError:
        return None
    finally:
        socket.setdefaulttimeout(old_timeout)


@dataclass
class HostResolutionCheck:
    """Does a machine's configured ``host:`` resolve to ITS tailnet address?

    ``matches is None`` means "could not determine" (no local ``tailscale``,
    the node wasn't found in this box's peer list, or ``host:`` didn't
    resolve at all) — that's a different, softer story than ``False``
    ("resolved, but to the wrong place") and callers must not conflate them.
    """

    matches: bool | None
    resolved_ip: str | None = None
    tailnet_ip: str | None = None
    magicdns_fqdn: str | None = None
    reason: str = ""


def check_host_resolution(
    machine: Machine, ts_map: dict[str, tuple[str, str]] | None
) -> HostResolutionCheck:
    """Compare ``machine.host``'s DNS resolution against what *ts_map*
    (from :func:`tailscale_ip_map`) says this tailnet node's real address
    is. Pure function of its inputs — no I/O — so it's unit-testable
    without a live tailnet or DNS resolver.
    """
    if ts_map is None:
        return HostResolutionCheck(
            matches=None, reason="tailscale not available locally — skipped"
        )

    peer = ts_map.get(machine.name.strip().lower())
    if peer is None:
        # `machine.name` and `machine.host`'s leading label don't always
        # agree (host aliases, an already-FQDN host, ...) — fall back to
        # the host's own short label before giving up.
        peer = ts_map.get(machine.host.split(".")[0].strip().lower())
    if peer is None:
        return HostResolutionCheck(
            matches=None,
            reason=f"{machine.name!r} not found in local tailscale peer list — skipped",
        )

    tailnet_ip, magicdns_fqdn = peer
    resolved = resolve_host_ip(machine.host)
    if resolved is None:
        return HostResolutionCheck(
            matches=None,
            tailnet_ip=tailnet_ip,
            magicdns_fqdn=magicdns_fqdn,
            reason=f"{machine.host!r} did not resolve at all",
        )
    if resolved == tailnet_ip:
        return HostResolutionCheck(
            matches=True,
            resolved_ip=resolved,
            tailnet_ip=tailnet_ip,
            magicdns_fqdn=magicdns_fqdn,
        )
    return HostResolutionCheck(
        matches=False,
        resolved_ip=resolved,
        tailnet_ip=tailnet_ip,
        magicdns_fqdn=magicdns_fqdn,
        reason=(
            f"{machine.host!r} resolves to {resolved}, not this machine's "
            f"tailnet address {tailnet_ip} — a LAN DNS entry is very likely "
            "shadowing MagicDNS for this name"
        ),
    )


# #4393: a plain TCP/HTTP probe's own `connection refused` vs `timed out`
# split (see `classify_error` above) already tells "host up, nothing
# listening" apart from "host didn't answer at all" — but on the night this
# was reported, dellserver (an upstream dependency, #1712) going into
# emergency-mode boot made dell64's agent refuse to start config-free, got
# systemd-restart-rate-limited to a PERMANENT failure once dellserver's
# outage window closed, and then sat OFFLINE for the rest of the night
# reading identically to a known, unrelated, already-understood problem
# (dell64's Windows Modern Standby sleep). `OFFLINE` only proves "nothing is
# listening"; it can't by itself say WHY, and "why" is exactly what decides
# whether a human needs to walk to the box or just run one remote command.


@dataclass
class SshCrashCheck:
    """Result of an opportunistic SSH probe for a crash-looped `coord-agent`
    (#4393). ``crashed`` is a tri-state, never a plain bool, because a probe
    that *can't* determine the answer must say so rather than default to
    either "fine" or "crashed" (#2096: a gate that can only ever report one
    verdict isn't a gate):

    - ``True`` — confirmed: the remote host's own `systemctl --user
      is-failed coord-agent` reports ``failed``. The host itself answered
      SSH, so it is NOT physically unreachable — only its agent supervisor
      unit is wedged, which a restart fixes.
    - ``False`` — confirmed healthy: the unit reports actually running
      (``active``/``reloading``/``activating``), so `connection refused`
      has some OTHER cause (wrong port, firewall, the agent bound to a
      different address) that this probe cannot name.
    - ``None`` — could not determine whether the unit is crash-looped.
      This covers no local `ssh` binary, no key/agent access, the host
      unreachable over SSH too, a timeout, a supervisor this probe
      doesn't recognize (e.g. launchd, which has no `systemctl` to ask) —
      and also a unit that reports ``inactive``/``deactivating``
      (``stopped`` is then ``True``): that is NOT "running" either, so it
      must never be folded into ``crashed=False``, but it is also not the
      same as a crash-loop — see ``stopped``. Every one of these reads as
      "unknown"/"not running", never as a guess.
    """

    crashed: bool | None
    detail: str = ""
    stopped: bool = False
    """``True`` when the unit was confirmed stopped/not-loaded
    (``inactive``/``deactivating``) rather than merely undetermined —
    distinct from ``crashed`` because a cleanly-stopped unit (or one never
    started, or not installed) is not the same finding as a crash-loop,
    even though the remedy is the same shape: start it."""


def ssh_agent_crash_check(
    machine: Machine,
    *,
    timeout: float = 8.0,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> SshCrashCheck:
    """Best-effort SSH round trip: is *machine*'s `coord-agent` systemd user
    unit specifically in a FAILED (crash-looped) state right now?

    Only meaningful to call for a host that already read `OFFLINE`
    (`connection refused`, not a timeout) — that state means the KERNEL on
    the remote host actively rejected the connect, which is itself evidence
    the host is up and routable. A `TIMEOUT`/`DNS_ERROR` host never
    answered the original probe at all, so spending an SSH round trip to
    ask it the same question again would not tell us anything new; callers
    should skip this probe for those states rather than call it anyway.

    This never raises: an `OSError` (no local `ssh`, DNS failure) or an SSH
    timeout both resolve to ``SshCrashCheck(crashed=None, ...)`` — this is
    an opportunistic diagnostic layered on top of an already-reported
    OFFLINE, never a second, independently-drifting reachability gate
    (#2096's "one question, one answer": `check_machine`'s HTTP probe is
    still the one thing that decides *online or not*).

    *runner* defaults to `subprocess.run` and exists so a caller — or a
    test — can substitute a fake without a real `ssh` invocation.
    """
    run = runner or subprocess.run
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={max(1, int(timeout))}",
        "-o", "StrictHostKeyChecking=accept-new",
        machine.host,
        "XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user is-failed "
        "coord-agent 2>&1",
    ]
    try:
        result = run(cmd, capture_output=True, text=True, timeout=timeout + 5.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return SshCrashCheck(crashed=None, detail=f"ssh probe failed: {exc}")
    out = (result.stdout or "").strip().lower()
    if out == "failed":
        return SshCrashCheck(
            crashed=True,
            detail="systemctl --user is-failed coord-agent: failed",
        )
    # Only a unit that is actually up counts as "running" — `inactive` and
    # `deactivating` mean stopped/not-loaded, not crash-looped, but they
    # are just as un-running as "unknown" and must never read as
    # `crashed=False` ("confirmed healthy"), a verdict the observation
    # doesn't support.
    if out in ("active", "activating", "reloading"):
        return SshCrashCheck(
            crashed=False,
            detail=f"systemctl --user is-failed coord-agent: {out}",
        )
    if out in ("inactive", "deactivating"):
        return SshCrashCheck(
            crashed=None,
            stopped=True,
            detail=f"systemctl --user is-failed coord-agent: {out}",
        )
    return SshCrashCheck(
        crashed=None,
        detail=(out or (result.stderr or "").strip().lower() or "no output"),
    )


@dataclass
class StatusResult:
    """Result of fetching /status from an agent.

    On success, ``data`` holds the parsed response and ``error`` is None.
    On failure, ``data`` is None and ``error`` describes what went wrong.
    """

    data: dict | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.data is not None


def fetch_status(machine: Machine, timeout: float = DEFAULT_TIMEOUT) -> StatusResult:
    """GET /status from a machine. Returns a StatusResult (never None)."""
    try:
        resp = httpx.get(
            f"http://{machine.host}:{AGENT_PORT}/status", timeout=timeout
        )
        resp.raise_for_status()
        return StatusResult(data=resp.json())
    except httpx.HTTPStatusError as exc:
        return StatusResult(error=f"HTTP {exc.response.status_code}")
    except (httpx.ConnectTimeout, httpx.ReadTimeout):
        return StatusResult(error="timeout")
    except httpx.ConnectError as exc:
        return StatusResult(error=f"connection error: {exc}")
    except (httpx.HTTPError, ValueError) as exc:
        return StatusResult(error=str(exc))


def probe_reachable(
    machine: Machine,
    *,
    status_fetcher: Callable[..., StatusResult] | None = None,
    timeout: float | None = None,
) -> tuple[bool, str]:
    """Whether *machine*'s agent answers a live liveness probe right now.

    #3353: this is deliberately built on :func:`fetch_status` (``GET
    /status``, i.e. ``AgentServer.list_assignments()``) rather than
    :func:`check_machine` (``GET /health``). ``/health`` computes several
    TTL-cached sections (disk, tool versions, the H-1 check registry) and a
    cold-cache recompute can run into the seconds (#3344) — exactly the
    latency/false-negative risk a liveness gate must not bake into a
    dispatch decision. ``/status`` carries none of that: it is a cheap,
    synchronous read of in-memory assignment state.

    Returns ``(reachable, reason)`` — *reason* is ``""`` on success, else
    the classified network failure (:attr:`StatusResult.error`), so a
    caller can report WHY a candidate was skipped rather than just THAT it
    was.

    *status_fetcher* defaults to :func:`fetch_status` and exists so a
    caller — or a test — can substitute a fake without a real network call.
    This is the ONE seam :func:`coord.dispatch.select_fix_machine` (#3208)
    and :func:`coord.conflict_fix.select_conflict_fix_machine` (#3353) both
    probe liveness through, rather than two independently-drifting answers
    to "is this machine up" (#2096, "one question, one answer").

    *timeout*, when given, is forwarded to the fetcher as a keyword
    argument; left as ``None`` (the default) it is omitted entirely so a
    caller-supplied fake fetcher that only accepts ``(machine)`` — like
    every one of :func:`coord.dispatch.select_fix_machine`'s own tests —
    keeps working unchanged.
    """
    fetch = status_fetcher or fetch_status
    result = fetch(machine, timeout=timeout) if timeout is not None else fetch(machine)
    return result.ok, (result.error or "")


# #3371: CREDENTIAL-HEALTH TIMEOUT is deliberately much SHORTER than
# DEFAULT_TIMEOUT/check_machine's own budget. `/health` computes several
# TTL-cached sections and a cold-cache recompute can run into the seconds
# (#3344, see `probe_reachable`'s own docstring above for why liveness
# routing avoids `/health` entirely for that reason) — but THIS probe has
# an existing, already-accepted precedent for eating that risk anyway:
# `coord.review._fetch_agent_advertised_repos` has hit `/health` with a
# short timeout as a "preventative pre-filter, not a blocking gate" since
# before this issue, fail-open on any timeout. This mirrors that contract
# exactly rather than inventing a second one.
CREDENTIAL_PROBE_TIMEOUT = 2.0


def claude_credential_reachable(
    machine: Machine, *, timeout: float = CREDENTIAL_PROBE_TIMEOUT,
) -> bool:
    """Live ``GET /health`` probe (#3371): is *machine*'s claude credential
    NOT confirmed dead right now?

    This is the network half of the single source of truth
    :func:`coord.prereqs.claude_credential_ok` is the pure half of — a
    "not routable" gate must ask the same question the free-text `coord
    plan` hint (`coord.brain.build_prompt`) and `coord doctor` already ask,
    never a second, independently-drifting one (#2096).

    Returns ``True`` — meaning "still a candidate" — for every case where
    this CAN'T prove the credential dead: unreachable, timed out, a non-200
    response, unparsable JSON, or an agent too old to report
    ``tool_versions`` at all. A probe that can't answer must never itself
    take a host out of the routing pool; only a probe that answers, and
    answers "dead", may (matches `claude_credential_ok`'s own degrade-to-
    healthy contract, just reached over the wire instead of from an
    already-fetched dict).

    Returns ``False`` only when the probe actually succeeds and
    ``tool_versions["claude"]`` reads as broken — the same live signal
    `coord doctor` already renders as ``✗ claude: ...``, now consulted
    BEFORE a dispatch is routed instead of only discovered from a $0
    turn-1 failure afterwards (#3367).
    """
    try:
        resp = httpx.get(f"http://{machine.host}:{AGENT_PORT}/health", timeout=timeout)
        if resp.status_code != 200:
            return True
        data = resp.json()
    except Exception:  # noqa: BLE001 — fail-open: a broken probe never excludes
        return True
    if not isinstance(data, dict):
        return True
    from coord.prereqs import claude_credential_ok  # noqa: PLC0415 — leaf import

    tool_versions = data.get("tool_versions")
    return claude_credential_ok(tool_versions if isinstance(tool_versions, dict) else None)


def fetch_repos(machine: Machine, timeout: float = DEFAULT_TIMEOUT) -> dict | None:
    """GET /repos. Returns None on network error (per-repo errors come back inside the dict)."""
    try:
        resp = httpx.get(
            f"http://{machine.host}:{AGENT_PORT}/repos", timeout=timeout
        )
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError):
        return None


def fetch_log(
    machine: Machine,
    assignment_id: str,
    *,
    since: int = 0,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, bytes]:
    """GET /logs/{id} from a machine. Returns (status_code, body)."""
    url = f"http://{machine.host}:{AGENT_PORT}/logs/{assignment_id}"
    params = {"since": since} if since else None
    resp = httpx.get(url, params=params, timeout=timeout)
    return resp.status_code, resp.content


def inject_message(
    machine: Machine,
    assignment_id: str,
    text: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, dict]:
    """POST /inject/{id} to send `text` as a new user message to a running
    worker.  Returns (status_code, response_body_dict).  Returned status:
    202 on delivery, 404 unknown assignment, 409 not running, 410 stdin
    closed, 400 bad body.
    """
    url = f"http://{machine.host}:{AGENT_PORT}/inject/{assignment_id}"
    resp = httpx.post(url, json={"text": text}, timeout=timeout)
    try:
        body = resp.json()
    except Exception:
        body = {"error": "non-json response", "raw": resp.text[:200]}
    return resp.status_code, body


@dataclass
class CancelResult:
    """Result of ``POST /cancel/{id}`` to an agent — the only mechanism that
    can stop a HEADLESS worker (#3223).  A ``claude -p`` review/work leg
    dispatched by the agent (``interactive=False``, the normal shape for an
    auto-loop review) is a plain subprocess tracked in the agent's own
    ``_assignments`` dict; it has no tmux session at all, so a tmux
    ``kill-session`` targets a session that never existed and silently does
    nothing. This is the same endpoint ``coord stop`` posts to — one seam,
    so "did this assignment actually get cancelled" has one answer instead
    of two implementations that could quietly disagree.

    ``ok`` is derived from the agent's own POST-cancel status, not from the
    absence of an exception (#2096): ``AgentServer.cancel`` blocks on
    ``proc.wait()`` (SIGTERM then, on timeout, SIGKILL) before returning, so
    a ``status == "cancelled"`` response is a real post-action observation
    that the process was reaped — not just proof the request was sent.
    """

    ok: bool
    status: str | None = None
    dirty_worktree_reason: str | None = None
    error: str | None = None


def cancel_assignment(
    machine: Machine,
    assignment_id: str,
    *,
    rescue: bool = False,
    push_mode: str | None = None,
    timeout: float = 20.0,
) -> CancelResult:
    """POST /cancel/{id} to `machine` and confirm the agent actually stopped
    it. Never raises: network/HTTP/decode failures all come back as
    ``CancelResult(ok=False, error=...)`` so a caller sweeping several
    assignments can't have one unreachable machine blow up the sweep.
    """
    params: dict[str, str] = {}
    if rescue:
        params["rescue"] = "1"
    if push_mode:
        params["push_mode"] = push_mode
    url = f"http://{machine.host}:{AGENT_PORT}/cancel/{assignment_id}"
    try:
        resp = httpx.post(url, params=params or None, timeout=timeout)
    except Exception as e:  # noqa: BLE001 — classify uniformly, never propagate
        _, reason = classify_error(e)
        return CancelResult(ok=False, error=reason)
    if resp.status_code == 404:
        return CancelResult(
            ok=False, error=f"unknown assignment {assignment_id!r} on {machine.name}"
        )
    if resp.status_code != 200:
        return CancelResult(ok=False, error=f"HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        return CancelResult(ok=False, error="invalid JSON from /cancel")
    status = data.get("status")
    ok = status == "cancelled"
    return CancelResult(
        ok=ok,
        status=status,
        dirty_worktree_reason=data.get("dirty_worktree_reason"),
        error=None if ok else f"agent reported status={status!r} after cancel",
    )


def clean_worktrees(
    machine: Machine,
    *,
    recent_secs: float = 300.0,
    protect: list[str] | None = None,
    timeout: float = 30.0,
) -> dict:
    """POST /worktree-clean to `machine` (#1220).

    Same endpoint the manual ``coord agent clean-worktrees`` CLI hits — this
    is the helper a fleet-wide *automatic* sweep (``coord.serve_app``'s tick
    loop) calls per machine.  Never raises: any network/HTTP/decode failure
    is folded into the returned dict's ``error`` field (``ok=False``) so one
    unreachable machine can't abort a sweep across the rest of the fleet.

    #1295: an optional *protect* list of assignment IDs the coordinator
    knows are still live (interactive sessions, dispatched-but-not-yet-
    finished work) is forwarded to the agent so those worktrees are kept
    even when the agent's own record has been lost (agent restart, DB
    reload race).  A None / empty *protect* is omitted from the request
    body so an older agent that doesn't know about the field sees the
    same wire shape as before.

    Returns ``{"ok": bool, "cleaned": int, "kept": int, "bytes_freed": int,
    "cargo_cache_bytes": int, "cargo_caches_evicted": int,
    "cargo_pruned_bytes": int, "cargo_over_cap": bool,
    "cargo_over_cap_reason": str | None, "error": str | None}``.  The
    ``cargo_*`` fields (#1402) report the shared cargo target cache's size
    after the agent's GC and how many per-repo caches it evicted; they are 0 /
    False against an agent too old to report them.  ``cargo_over_cap``
    (#2137) is the one that matters operationally — "the GC ran and could not
    get under cap" — and is forwarded here so a caller sees it at all.
    """
    url = f"http://{machine.host}:{AGENT_PORT}/worktree-clean"
    payload: dict[str, object] = {"recent_secs": recent_secs}
    if protect:
        payload["protect"] = list(protect)
    try:
        resp = httpx.post(url, json=payload, timeout=timeout)
    except Exception as e:  # noqa: BLE001 — classify uniformly, never propagate
        _, reason = classify_error(e)
        return {"ok": False, "cleaned": 0, "kept": 0, "bytes_freed": 0, "error": reason}
    if resp.status_code != 200:
        return {
            "ok": False,
            "cleaned": 0,
            "kept": 0,
            "bytes_freed": 0,
            "error": f"HTTP {resp.status_code}",
        }
    try:
        data = resp.json()
    except ValueError:
        return {
            "ok": False,
            "cleaned": 0,
            "kept": 0,
            "bytes_freed": 0,
            "error": "invalid JSON from /worktree-clean",
        }
    return {
        "ok": True,
        "cleaned": data.get("cleaned", 0),
        "kept": data.get("kept", 0),
        "bytes_freed": data.get("bytes_freed", 0),
        # #1402: shared cargo-cache GC counters.  ``.get`` defaults keep an
        # older agent (which doesn't report them) on the same wire shape.
        "cargo_cache_bytes": data.get("cargo_cache_bytes", 0),
        "cargo_caches_evicted": data.get("cargo_caches_evicted", 0),
        # #2137: intra-repo pruning counters plus the GC's give-up signal.
        "cargo_pruned_bytes": data.get("cargo_pruned_bytes", 0),
        "cargo_over_cap": bool(data.get("cargo_over_cap", False)),
        "cargo_over_cap_reason": data.get("cargo_over_cap_reason"),
        "error": None,
    }
