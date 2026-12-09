# Socket activation in front of a lane — viable, already implemented, and not free

Question: can `minimax-throttle-proxy` (:8794) sit behind systemd socket activation (or
`systemd-socket-proxyd`) so a restart stops producing `ECONNREFUSED`?

## Verdict

**Yes — and the gateway already implements it in-process, so `systemd-socket-proxyd` is not
needed.** The lane only lacks a `.socket` unit: `minimax-throttle-proxy` is a plain service
with `Restart=on-failure`, `RestartSec=5`, and no socket unit next to it, which is exactly why
the reboot window produced a refusal.

But socket activation converts a **fast refusal into a silent stall**. That is better during a
1–2 s restart and **much worse** if the unit stays down, because systemd does not close the
socket when the service dies. It is only safe paired with (a) the watchdog in this directory
and (b) a bounded first-byte expectation on the client. Read §4 before enabling it.

## 1. Evidence that the mechanism already exists

Gateway code (`src/anthropic_throttle_proxy/`):

- `_systemd_listen_sockets()` (proxy.py:9431-9461) reads `LISTEN_FDS` / `LISTEN_PID`, dups each
  inherited fd from 3 upward, sets non-blocking and hands them back.
- `main()` uses them when present: `if sockets: run_kwargs["sock"] = sockets` else
  `host`/`port` (proxy.py:9569-9574). So an inherited listening socket *is* the supported path.

NixOS module (`~/NixOS/modules/home/throttler-gateway.nix`):

- `socketActivation` option, **default `pkgs.stdenv.hostPlatform.isLinux`** (:214-222) —
  description: *"keeps the local port open while the Python proxy process restarts, so Claude
  Code clients do not receive ConnectionRefused during account switches or Home Manager
  service reloads."*
- Socket unit emitted at :712-726 (`ListenStream`, `Backlog=4096`, `NoDelay=true`,
  `Socket.Service = "throttler-gateway.service"`), service `After=`/`Requires=` at :674-677.
- Drain pairing: `TimeoutStopSec = shutdownDrainSeconds + 7` (:697), default 85 (:129-137),
  matching `SHUTDOWN_TIMEOUT_S` default 85 (config.py:54).

Live proof the two lanes differ:

| Measurement | Result |
|---|---|
| `systemctl --user is-active throttler-gateway.socket` | `active` |
| `systemctl --user show throttler-gateway.socket -p Listen` | `0.0.0.0:8765 (Stream)` |
| `ls ~/.config/systemd/user/minimax-throttle-proxy.socket` | absent (no socket for the lane) |

Two facts to carry over carefully: the live `:8765` socket listens on **0.0.0.0**, while the
module's `listenHost` default is `127.0.0.1` (:225-228) — do not copy the live unit for a lane;
and `SocketMode=` is a no-op for TCP sockets, so it is omitted below.

## 2. The lane's socket unit

```ini
# ~/.config/systemd/user/minimax-throttle-proxy.socket
[Unit]
Description=Socket for the MiniMax lane proxy (:8794)

[Socket]
# Loopback only: the lane's own env already sets THROTTLE_HOST=127.0.0.1.
ListenStream=127.0.0.1:8794
Backlog=4096
NoDelay=true

[Install]
WantedBy=sockets.target
```

and one drop-in so the unit cannot start without its socket, drains before it is killed, and
comes back by itself:

```ini
# ~/.config/systemd/user/minimax-throttle-proxy.service.d/30-socket-activation.conf
[Unit]
Requires=minimax-throttle-proxy.socket
After=minimax-throttle-proxy.socket

[Service]
# on-failure leaves the lane dead after a clean exit; with a socket in front the wrong
# behaviour is "port open, nobody serving", so the service must be more, not less, eager.
Restart=always
RestartSec=5

# Drain window must be <= TimeoutStopSec - 7, mirroring the gateway module (:697).
# 85 s is the wheel's default (config.py:54); raise both together (see §4).
Environment=THROTTLE_SHUTDOWN_TIMEOUT_S=85
TimeoutStopSec=92s

# A permanently failing start must not loop forever inside one Restart window:
# after this many failures the unit stays failed and the watchdog owns recovery.
StartLimitIntervalSec=60
StartLimitBurst=5
```

Install (operator, not part of this slice):

```sh
systemctl --user daemon-reload
systemctl --user enable --now minimax-throttle-proxy.socket
systemctl --user restart minimax-throttle-proxy
```

## 3. Why not `systemd-socket-proxyd`

It works (the binary is present: `/nix/store/0d0s3z0fv51klzy72ikqwh7vi1qz4hbr-systemd-262/lib/systemd/systemd-socket-proxyd`)
and it is what you use when the daemon cannot accept inherited fds. Here it is strictly worse:

```ini
# NOT recommended — kept only to answer the question concretely.
# minimax-lane.socket  ListenStream=127.0.0.1:8794 ; Service=minimax-lane-proxyd.service
# minimax-lane-proxyd.service
#   ExecStart=/nix/store/0d0s3z0fv51klzy72ikqwh7vi1qz4hbr-systemd-262/lib/systemd/systemd-socket-proxyd 127.0.0.1:8795
```
It adds a second process that can die, a second unit to supervise, and another hop for every
SSE token — while the gateway already accepts the inherited socket natively (§1). More moving
parts for the same property is the opposite of provider isolation.

## 4. The one risk: in-flight streams during a restart

With `ListenStream` in front, the kernel keeps the port accepting while the process is gone.
Concretely, on `systemctl --user restart minimax-throttle-proxy`:

1. systemd sends SIGTERM. aiohttp stops accepting **its** listener and waits
   `shutdown_timeout` (85 s) for in-flight streaming responses to finish; turns that exceed the
   window are cut (proxy.py:9559-9567 states exactly this).
2. systemd kills at `TimeoutStopSec` (92 s). A stream longer than 85 s is truncated mid-SSE —
   the client sees a short stream, not an error a retry layer would classify.
3. **New connections are still accepted into the backlog (4096) the whole time**, so a pane
   that connects during the window is *connected and unserved*. Before, it got an immediate
   `ECONNREFUSED` and could fall back; now it waits.

The MiniMax lane makes (2) worse than the default: its environment sets
`THROTTLE_UPSTREAM_SOCK_READ_TIMEOUT_S=3600`, so a single turn may legitimately stream for an
hour, and 85 s of drain truncates it. Raising `THROTTLE_SHUTDOWN_TIMEOUT_S` and
`TimeoutStopSec` together (e.g. 600/607) fixes the truncation and makes every restart a
10-minute drain — during which the accept backlog holds and panes wait.

Worst case if nothing else is watching: the unit fails permanently, the socket stays open, and
a pane blocks until its own read timeout — for this lane, up to an hour. **That is why socket
activation must never be enabled alone.** The required pairing:

| Piece | Role |
|---|---|
| `minimax-lane-watchdog.timer` (this directory) | HTTP probe → `reset-failed`/`restart`, so an open socket is never mistaken for a live lane and a dead unit is short-lived |
| Client bound on first byte (`client-fallback.md` §4-5) | The refusal path stops firing once the socket is always open; the client needs a bounded wait before it stops treating the lane as usable |
| `Restart=always` in the drop-in | Covers clean exits, which `on-failure` does not |

Choose **one** strategy per lane and say which:

- **Socket on** (recommended for this lane once the watchdog is installed): restarts are
  invisible, failures are absorbed by the watchdog, stalls are bounded by the watchdog period
  (30 s) plus restart time.
- **Socket off** (today): restarts are visible as `ECONNREFUSED`, and the client's single
  direct fallback makes them invisible to the operator anyway. Cheaper, and it is what the
  current unit already does.

Do not ship both assumptions at once: with an active socket there is no refusal left for
`client-fallback.md` to key on. Verify which state a lane is in with
`systemctl --user is-active <lane>.socket` before deciding that the fallback will cover an
outage.

## 5. Acceptance for enabling it

1. `systemctl --user stop minimax-throttle-proxy` (service only, socket still up):
   `curl -m 2 -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8794/__throttle/health`
   prints `000` **only after** curl's own connect succeeds — i.e. the connection is accepted and
   the request times out, not "connection refused". That is the property being bought.
2. `systemctl --user start minimax-throttle-proxy`: a queued request completes without a new
   client connection being refused (no `ECONNREFUSED` in the pane).
3. Restart while a stream is in flight: the stream either finishes (drain honoured) or ends
   after `TimeoutStopSec` — never a `connection reset` in the first second.
4. `systemctl --user show minimax-throttle-proxy.socket -p Listen` reads
   `127.0.0.1:8794 (Stream)` — not `0.0.0.0:8794`.
