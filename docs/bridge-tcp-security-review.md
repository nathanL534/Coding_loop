# Bridge TCP-Proxy Security Review

**Change under review:** Replace `network_mode: none` + unix-socket bind-mount with a socat TCP forwarder
(`127.0.0.1:7888 ↔ /tmp/claude-bridge.sock`) and a user-defined internal bridge network giving the
container access to `host.docker.internal:7888` only.

**Date:** 2026-04-22  
**Reviewer:** Claude Sonnet (security-review agent)

---

## 1. Invariant-by-invariant analysis

| # | Invariant | Status | Justification |
|---|-----------|--------|---------------|
| 1 | OAuth tokens never leave the host | **PRESERVED** | Container still has no bind-mount to `~/.claude/` or Keychain; `BRIDGE_URL` gives it HTTP access to the bridge only, not to credential storage. |
| 2 | Every Claude call passes through bridge policy; no direct Anthropic network path from the container | **PRESERVED WITH MITIGATION** | All `complete` calls still flow through the bridge. The container can reach `host.docker.internal:7888` (bridge proxy) but `api.anthropic.com` resolves to public IPs and is unreachable because the Docker network is declared `internal: true` (no default-route NAT). However — see threat-model delta below — `host.docker.internal` exposes ALL host TCP ports unless firewalled. The mitigation (socat bound to `127.0.0.1` only, plus a macOS `pf` rule blocking container→host except port 7888) closes this gap. |
| 3 | Budget enforced by bridge | **PRESERVED** | Transport change is opaque to budget.py; reserve-then-settle logic unchanged. |
| 4 | Kill-switch on host filesystem | **PRESERVED** | Kill-switch is evaluated in `bridge/main.py` before every subprocess spawn; it reads the host filesystem. TCP vs. unix socket makes no difference to that check. |
| 5 | Safety files read-only to container | **PRESERVED** | The `./safety:/safety:ro` bind-mount is unchanged. Network transport has no bearing on container filesystem permissions. |
| 6 | Telegram bot token on host | **PRESERVED** | Container still calls `/v1/notify` and `/v1/inbox` through the bridge. socat transparently forwards those HTTP calls to the same bridge process. Token never transits the container. |
| 7 | Audit log append-only, fsynced, mirrored | **PRESERVED** | Audit log is written by `bridge/audit.py` on the host side. Nothing in this change touches the audit path. |
| 8 | Diffs touching protected files require Telegram approval | **PRESERVED** | This is a policy enforced by `evolver_gate.py` and the manifest check, both host-side and unchanged. |
| 9 | Manifest verified on startup and every `/v1/complete` | **PRESERVED** | `bridge/manifest.py` runs on the host and verifies against `safety/manifest.sha256`. TCP transport does not affect the call path into bridge. |
| 10 | Autonomy decided by bridge via single-use inbox token | **PRESERVED** | `/v1/inbox` token issuance and validation remain inside the bridge process. The new transport is a transparent TCP proxy; token semantics are unchanged. |
| 11 | Container system prompt treated as untrusted (`<agent-hint>` wrapping) | **PRESERVED** | System-prompt sanitisation happens inside `bridge/policy.py`. The container still submits its system field in the request body; bridge still wraps it. Transport change is irrelevant. |
| 12 | Tool allowlist enforced; container cannot smuggle tool names | **PRESERVED** | `--allowed-tools` is constructed by `bridge/policy.py`, not by the container. Unchanged. |
| 13 | FTS5 queries phrase-quoted | **PRESERVED** | This is a memory-layer concern inside the agent itself; not affected by bridge transport. |
| 14 | Research fetches re-check domain allowlist on every redirect | **PRESERVED** | Lives in `agent/skills/research.py`; network transport of bridge calls is unrelated. |
| 15 | Approval flow wired end-to-end | **PRESERVED** | `/v1/approve-required` still resolves inside the bridge process that has Telegram credentials. socat forwards the call transparently. |

### Egress allowlist block

The existing egress table in SECURITY.md reads:

```
api.anthropic.com  -> DENY (use bridge)
api.telegram.org   -> DENY (use bridge /v1/notify)
<git-remote>       -> ALLOW
<google-apis>      -> ALLOW (Phase 4+)
<browser>          -> isolated, Phase 6+
everything else    -> DENY
```

Adding a route to `host.docker.internal:7888` is a **new allowed path** not yet listed in that table. It is
not listed in `allowlist.yaml` either (that file covers agent-action allowlisting, not network-layer egress).
The addition is intentional and narrowly scoped: the socat plist binds to `127.0.0.1` only, so the only
host service reachable through `host.docker.internal:7888` is the bridge forwarder. All other ports remain
inaccessible provided the mitigation firewall rule is applied (see §3).

**The `allowlist.yaml` file is not modified.** It governs agent-action approvals, not TCP egress.
This review documents the new network path; enforcement is at the OS (pf) + Docker network layer.

---

## 2. Threat model deltas

### 2a. New attack surface: loopback-bound socat forwarder

- socat listens on `127.0.0.1:7888`. Binding to loopback (not `0.0.0.0`) means it is not reachable from
  the LAN or from other machines. Only processes on `localhost` and the OrbStack Linux VM (which maps
  `host-gateway` to the macOS loopback) can connect.
- socat runs as user `nathan_mini` with no elevated privileges. A compromise requires `nathan_mini` to
  already be compromised — equivalent to compromising the bridge process itself.
- socat is a single-purpose forwarder with no authentication of its own. This is acceptable because the
  bridge performs all authentication and policy enforcement.

### 2b. Can a compromised container reach anything on the host besides the bridge?

**Yes — this is the primary gap.** When `network_mode` changes from `none` to a user-defined bridge network
with `extra_hosts: [host.docker.internal:host-gateway]`, the container gains a route to the host IP.
`host.docker.internal` resolves to the macOS host's bridge IP (typically `192.168.65.1` in OrbStack), and
the container can attempt TCP connections to **any port** on that IP, not just 7888.

Exposed services on the host loopback that a compromised container could potentially reach:

- Other localhost HTTP services (dev servers, admin consoles on high ports)
- The bridge unix socket is NOT directly reachable (it's a socket, not a TCP port), but any TCP service
  bound to `0.0.0.0` or to the host bridge IP would be reachable
- OrbStack's own management API (if bound to the bridge IP)
- Any other `socat` or port-forward listeners

**Mitigation required:** A macOS `pf` rule that restricts outbound connections from the container's subnet
to the host to port 7888 only. See §3.

### 2c. Does host.docker.internal give the container arbitrary host TCP access?

Yes, as described in 2b. Without the `pf` rule the answer is: **the fix alone is insufficient.**
With the `pf` rule blocking everything except 7888 on the container→host path, the exposure is closed.

### 2d. Does relaxing network_mode: none to a user-defined bridge expose the container to other containers?

Using `internal: true` on the user-defined bridge network prevents the Docker daemon from adding a default
NAT/masquerade rule, so the container cannot reach the public internet. However, multiple containers on the
**same** user-defined network would be able to reach each other. Mitigation: the user-defined network is
dedicated to this single container (no other containers are joined to it in `docker-compose.yml`). If
other containers are added later, they must not share this network without review.

The container is **not** added to `docker`'s default bridge network, so it cannot reach other containers on
the default bridge.

### 2e. DNS leakage

Docker's embedded DNS resolver (`127.0.0.11`) will resolve hostnames even on an `internal: true` network.
A compromised container can enumerate DNS records. This is considered acceptable: DNS resolution alone
does not grant connectivity when the network has no default route.

---

## 3. Mitigations to apply

The implementation will close the gaps identified above with the following measures:

1. **socat bound to 127.0.0.1 only.** The plist uses `TCP-LISTEN:<port>,bind=127.0.0.1,...`.
   This ensures the forwarder is not reachable from LAN interfaces.

2. **Docker network declared `internal: true`.** No NAT/masquerade rule → no default route to public
   internet from inside the container. `api.anthropic.com` and `api.telegram.org` remain unreachable.

3. **macOS pf firewall rule restricting container→host to port 7888.** The OrbStack Linux VM presents to
   macOS as a network interface. A `pf` anchor rule will permit only TCP to host port 7888 from the
   container subnet, and block all other traffic to the host. This closes the arbitrary-port-access gap
   identified in 2b/2c.
   
   Rule to add to `/etc/pf.anchors/com.nathan.coding-loop` (loaded via `/etc/pf.conf`):
   ```
   # Allow container → bridge proxy only
   pass out quick proto tcp from <container_subnet> to 127.0.0.1 port 7888
   block out quick proto tcp from <container_subnet> to 127.0.0.1
   ```
   
   **Note:** OrbStack's host-gateway address from inside the container is the host's bridge IP
   (not `127.0.0.1` directly). The pf rule must cover that IP. This must be verified post-deploy
   with `docker network inspect` and `docker exec ... getent hosts host.docker.internal`.

4. **Dedicated internal network with no other containers.** The `agent-net` network in
   `docker-compose.yml` is not shared with any other service.

5. **Port 7888 chosen from ephemeral-free range.** Confirmed unused with `lsof` before implementation.

6. **Verification step confirms no public egress.** Post-deploy test
   `nc -zv 1.1.1.1 443` inside the container must fail; if it succeeds the network is not truly internal
   and must be fixed before the system is considered production.

---

## 4. Verdict

**SAFE WITH THE LISTED MITIGATIONS**

All 15 invariants are preserved. The new attack surface (arbitrary host TCP access via `host.docker.internal`)
is real and must be closed with the `pf` rule described in §3 mitigation #3 before this is considered
fully hardened. The remaining changes (socat loopback binding, `internal: true` network, dedicated network
with single container) are sound.

The implementation may proceed to Phase B. The `pf` rule must be documented and applied. If the pf anchor
setup is skipped or fails, the supervisor should be informed and the system should be treated as
"partially hardened" until it is in place.
