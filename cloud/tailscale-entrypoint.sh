#!/bin/sh
# Joins the tailnet without root networking, offers a SOCKS5 proxy on localhost:1080,
# and sends that proxy's traffic out through the home exit node.
set -e
tailscaled --tun=userspace-networking --socks5-server=localhost:1080 --outbound-http-proxy-listen=localhost:1081 >/tmp/tailscaled.log 2>&1 &
# Never stop the app over this: an expired key or an offline exit node should only break downloads.
timeout 60 tailscale up --authkey="$TAILSCALE_AUTHKEY" --hostname="modal-$(hostname | cut -c1-12)" --exit-node="$EXIT_NODE" --accept-routes \
  || echo "tailscale didn't connect, so YouTube downloads will fail: see /tmp/tailscaled.log" >&2
exec "$@"
