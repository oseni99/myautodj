# Cloudflare sign-in with Modal music

The local implementation uses Cloudflare Workers and D1 for accounts and sessions. Modal handles music and stores song memberships in the existing R2 storage. Login, signup, logout and session checks do not call Modal.

New accounts use one fixed salted scrypt format, N=512, r=8, p=1. There is no password recovery, account import, old-password verifier or conversion flow. The old test account must be cleared as part of a coordinated production switch, not converted.

Names in `MYDJ_ADMINS` are reserved from public signup. It is a Worker secret (`npx wrangler secret put MYDJ_ADMINS`), so the public repository doesn't name the admin account. Provision the owner's account privately in D1; existing admin accounts can use normal sign-in.

## Current verification

Local checks cover fresh registration and login with the backend stopped, unique usernames during concurrent signup, logout revocation, signed backend identities, empty libraries and backend restart. Browser-logic tests cover login timeouts, service errors and storage isolation.

The earlier hash benchmark measured 0.55 to 0.60 ms CPU locally. This is not a measurement of complete sign-in on Cloudflare. The isolated Cloudflare test passed through the connected MCP. Successful login used 3 ms median CPU, with a 7 ms recorded maximum. All 110 HTTP checks passed, and 108 CPU log records were returned. Temporary test resources were deleted. Real accounts and production audio were untouched. See [the cloud test report](../../.audit/cloud-signin-check.md).

## Run locally

From this directory:

```sh
npm ci
npm test
npm run check:local
```

The existing `helper/.venv` environment must be installed. The integration check creates temporary D1 storage, a synthetic account, a signing key and an isolated library. It starts and stops the actual local Worker and Python backend. It never uses the real R2 bucket.

For a browser preview:

```sh
node tests/local-integration.mjs --preview
```

It prints the local URL and synthetic credentials. Stop it with Ctrl+C. Preview rate limits are raised so repeated tests do not lock out the browser; production configuration limits auth to 10 attempts per minute per IP at each Cloudflare location, and wake calls to 2.

## Configure an isolated Cloudflare test

Follow [the approved implementation plan](../../docs/fast-sign-in-plan.md). These steps reproduce the completed isolated test. Production release remains separate.

1. Use the connected Cloudflare MCP, or authenticate Wrangler to the intended account. Keep its free plan. Do not activate paid services.
2. Create a separate test D1 database and Worker. Replace the placeholder database ID in a private copy of `wrangler.jsonc`. Keep the product domain and production D1 untouched.
3. Apply `schema.sql`. Set the test Worker secrets `MYDJ_KEY` and `MYDJ_INVITE`, using synthetic values. Set `SIGNUPS_ENABLED=true` for the isolated test.
4. Keep the rate-limiter namespace IDs unique within the account. The example IDs in `wrangler.jsonc` must not collide with other Workers' limiters.
5. Deploy built assets to the isolated test Worker. Enable its own test address. The checked-in configuration has `workers_dev=false` and no production route.
6. Measure complete successful and failed login requests, plus signup, on Cloudflare. Inspect actual CPU metrics, errors and cold and warm requests. Confirm fresh authentication works with Modal unavailable.

The entire request must fit the free 10 ms CPU budget. The local hash cost leaves room for D1 results, validation and session creation, but only a deployed measurement can establish that it fits. Network wait and CPU time are separate measurements.

## Prepare the production switch

Keep signup paused until the coordinated switch is verified. Back up the old account, membership and jam records privately before clearing them. Clear the discarded account's credentials and membership records and active test jams. Leave R2 audio files untouched and unassigned. Do not import accounts from the isolated test database.

Apply `schema.sql` to a new production D1 database. Configure its ID, the product route, admin names and unique rate-limiter namespaces. Keep `LOCAL_TEST` absent in production. Build assets with `npm run build`. Preserve the preceding `public` directory so older HTML can still request its script version.

Set the same `MYDJ_KEY` secret on Worker and Modal. The Worker uses this key to sign short-lived backend requests. Modal's deployment enables `MYDJ_EDGE_AUTH=1` and fails closed without the key. No additional cryptography dependency or key pair is needed.

Deploy compatible Worker and Modal code together. Old browser cookies cannot authenticate the new Worker or direct Modal requests. New registrations start with an empty library, including the first account. Check login, library retry, logout, jam links and administrator access before reopening signup.

Production switched on 2026-11-04 UTC. All four legacy accounts and their memberships were reset after an explicit approval and private backup. Signup is enabled at https://dj.cmdsocialapp.com. Audio remains intact and unassigned. See [the release record](../../.audit/production-release.md).

## Modal's proxy key

Modal refuses any request without the Worker's proxy key (`requires_proxy_auth=True` in `cloud/web.py`), at its own front door, before a container starts. Without it, a request straight to the modal.run address woke the web app for about 20 minutes just to be refused. The Worker sends the key on every backend request (`MODAL_KEY`, `MODAL_SECRET`), replaces any the browser sent, and fails closed without it.

Switch on in this order, so the site never breaks:

1. In Modal, Settings, Proxy Auth Tokens: create a token. It shows an id (`wk-…`) and a secret (`ws-…`).
2. From this directory: `npx wrangler secret put MODAL_KEY`, then `npx wrangler secret put MODAL_SECRET`, pasting each.
3. Deploy the Worker. Modal ignores the key until step 4.
4. Deploy Modal: `helper/.venv/bin/modal deploy cloud/web.py`.

Then a request to the modal.run address with no key answers 401 at once, and the site works as before.

## How identity works

D1 stores usernames, salted password hashes and session-token digests. The browser receives a random session token in a Secure, HttpOnly, SameSite=Lax cookie for 30 days. Logout deletes the token record. Expired sessions are refused and pruned on successful sign-in. The readable username cookie is only a label.

The Worker verifies the D1 session before proxying private requests. It strips incoming identity headers and cookies, then signs the username, method, exact path with query, purpose and two-minute expiry. Modal verifies those fields with the shared key. A wake identity permits only the wake endpoint and cannot access a library.

Song membership lives separately in `users.json` as `{name: {"songs": [...]}}`. The backend creates a user's empty record durably once. It does not give unassigned songs to the first new account. Requests and response headers also bind browser state to the verified account, preventing stale tabs from submitting another account's saved queue.

Static assets use explicit routes. Protected responses use `Cache-Control: no-store`. Audio redirects, streaming and range headers pass through. The bench remains administrator-only. The player icon's existing address is included in the asset build.

## Rollback

Keep previous deployments and the private pre-reset backup until the new version passes production checks. Preserve any newly created D1 accounts and current memberships during rollback. Do not restore old credentials or overwrite new song ownership without an explicit recovery decision.

## References

- [Workers CPU limits](https://developers.cloudflare.com/workers/platform/limits/)
- [D1 free allowances](https://developers.cloudflare.com/workers/platform/pricing/#d1)
- [Native rate limiting](https://developers.cloudflare.com/workers/runtime-apis/bindings/rate-limit/)
