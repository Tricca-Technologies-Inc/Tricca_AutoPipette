# `tapd` and the kiosk stay loopback-only forever; remote access is a reverse-proxy concern

**Status:** accepted

Neither `tapd`'s control plane nor the kiosk has any application-level
authentication (see #32). We decided this stays permanent — no login, token,
or origin check gets built into either process — because the trust boundary
that matters here isn't "who can authenticate to this web app," it's "who has
network access to this exact host": an unauthenticated request here doesn't
leak data, it moves a gantry and drives a syringe. Building and maintaining
auth logic in either process would be new attack surface for a threat model
("stray/malicious request on the local network") better solved by never
exposing the socket in the first place.

Future multi-machine access (e.g. checking on a rig from another room over a
private Tailscale network) is accepted as a real future need, but is
deliberately **not** solved by widening `tapd`'s or the kiosk's own bind
address. The intended shape is a same-box reverse proxy (e.g. `tailscale serve`
pointed at the existing loopback port) sitting on the tailnet-facing side and
forwarding to loopback — Tailscale's own ACLs/auth do the vetting, and
`tapd`/the kiosk never bind anywhere but `127.0.0.1`. This keeps the "loopback
only" invariant literally true in the code regardless of what's layered in
front of it on the network side, and answers #32's open question of whether
remote reachability is needed at all: yes, but only via a proxy in front of an
unchanged bind, never by changing the bind itself.

## Amendment (2026-12-15, issue #384): the kiosk on the lab network

The owner chose to open the kiosk to the lab network the way Mainsail already is: the rig's nginx serves the kiosk at `http://<rig>/` and Mainsail moves to `:8001` (cb1-autopipette#149). Remote access later goes through Cloudflare rather than Tailscale (cb1-autopipette#153), and is still a same-box proxy in front of the unchanged loopback bind.

What still holds: the kiosk and `tapd` bind `127.0.0.1` only, and every way in from the network is a proxy on the rig itself.

What changes:

- The kiosk answers to the host names a rig lists in `AUTOPIPETTE_KIOSK_ALLOWED_HOSTS`, as well as loopback, and to any IP address. The name list is explicit, never a wildcard, because it is the DNS-rebinding guard. An address literal can't be rebinding, which needs the attacker's own domain name, so addresses aren't listed: a rig's address can change, and at boot Wi-Fi may come up after the kiosk.
- A POST's `Origin` may be `https://` on the kiosk's own host, for a proxy that terminates TLS.
- `GET /webcam` hands a browser that came through the proxy the camera URL on that browser's host name.

The exposure is stated plainly: anyone on the lab network can drive the machine without a login, the same as through Mainsail and Moonraker today (owner's choice, 2026-12-14). A login is added only with the per-user identity from Cloudflare Access (#382), before any public hostname.
