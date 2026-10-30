#!/bin/sh
# Joins the tailnet without root networking, offers a SOCKS5 proxy on localhost:1080,
# and sends that proxy's traffic out through the home exit node.
set -e
tailscaled --tun=userspace-networking --socks5-server=localhost:1080 --outbound-http-proxy-listen=localhost:1081 >/tmp/tailscaled.log 2>&1 &
KEY="$TAILSCALE_AUTHKEY" TAGS=""
case "$KEY" in
  # An OAuth client secret never expires; its nodes must carry the client's tag, and are removed once offline.
  tskey-client-*) KEY="${KEY%%\?*}?ephemeral=true&preauthorized=true" TAGS="--advertise-tags=tag:mydj-cloud" ;;
esac
# In the background, so the app answers while it connects (about 4 s of a cold start); never stop the
# app over it: an expired key or an offline exit node should only break downloads.
# shortcut: a download started in a cold start's first seconds can fail once; retry it if that ever matters.
(timeout 60 tailscale up --authkey="$KEY" $TAGS --hostname="modal-$(hostname | cut -c1-12)" --exit-node="$EXIT_NODE" --accept-routes \
  || echo "tailscale didn't connect, so YouTube downloads will fail: see /tmp/tailscaled.log" >&2) &
exec "$@"
