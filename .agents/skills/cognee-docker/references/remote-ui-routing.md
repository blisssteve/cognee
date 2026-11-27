# Local and remote browser routing

## Diagnose before rebuilding

1. Inspect the frontend's effective `COGNEE_BACKEND_URL`, `COGNEE_INTERNAL_BACKEND_URL` and relevant `NEXT_PUBLIC_*` settings without printing credentials. Fetch the actual served runtime configuration and inspect browser network requests; an environment value alone does not prove every caller uses it.
2. Separate the three address spaces:
   - Browser on the server: a loopback API URL may be valid.
   - Browser on another tailnet device: loopback addresses that device, not the Cognee server; use the reachable tailnet API origin or an explicitly configured same-origin proxy.
   - Frontend server/container: use the internal service URL, such as `http://cognee:8000`; never expose that Docker-only hostname as a browser endpoint.
3. Search authentication providers, sign-in forms, user bootstrap helpers, API-key pages and server-side route handlers for direct `localhost:8000` or `NEXT_PUBLIC_LOCAL_API_URL` fallbacks. Route browser callers through one runtime-aware resolver and server callers through an internal resolver. Build-time public variables may remain baked into JavaScript even when runtime environment variables are correct.
4. Check both the UI login page and API health through the actual proxy hostname. Perform an OPTIONS request with the real UI Origin and requested headers; verify the returned allow-origin and credentials policy. Keep database ACLs and authentication enabled rather than working around CORS by weakening authorization.
5. Verify the sign-in path in the deployed Next route manifest or source instead of guessing `/login` or `/auth/login`; local-auth builds may use `/local-login`.
6. If HTTP succeeds but the automation browser appears blank, inspect `document.visibilityState`, hidden ancestors, loaded scripts and resource errors. Foreground the actual tab and retest: React streaming can leave content hidden while animation-frame callbacks are throttled in a background tab. Do not unhide React's containers with CSS or claim a source defect without a foreground reproduction.
7. Accept the fix only when the remote browser's authentication and data requests target the intended reachable origin. Distinguish rendered login, successful login and successful authorized retrieval; each is a separate gate.

## Reproducible proxy configuration

Preserve proxy service names and their target ports through cutover. Check file-based proxy configuration as well as Docker labels; absence of labels does not prove a file-configured route is missing. Restore canonical host bind paths in deployment manifests rather than copying Docker Desktop's transient `/run/desktop/...` inspection paths, which are not stable recreation inputs. Never publish secret-bearing rendered Compose output; use quiet validation and protected environment files.
