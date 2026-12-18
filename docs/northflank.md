# Run the renderer on Northflank

Use one [combined service](https://northflank.com/docs/v1/application/getting-started/build-and-deploy-your-code).
Northflank builds the renderer from Git and provides an HTTPS hostname. You don't
need a database, a volume, a domain or a local Python installation. The ESP32 is
still configured and flashed locally.

## 1. Connect a repository

Create a Northflank project and [link your Git account](https://northflank.com/docs/v1/application/getting-started/link-your-git-account).
On GitHub, choose **Only select repositories** and select just your public repository
or fork. Northflank doesn't need access to your private repositories. Keep private
settings out of Git. Check the current [Sandbox limits and payment verification requirements](https://northflank.com/pricing).

Choose **Create new → Service → Combined**. Select your repository and branch
(normally `main`). Configure these settings before creating the service:

| Setting | Value |
| --- | --- |
| Build type | Dockerfile |
| Dockerfile location | `/renderer/Dockerfile` |
| Build context | `/renderer` |
| Instances | 1 |
| Start command | Leave the image default |
| Networking | One **public HTTP** port, **8080** |
| Readiness check | **TCP** on **8080** |

Both [build paths](https://northflank.com/docs/v1/application/build/build-with-a-dockerfile)
are relative to the repository root. The image runs as a non-root user and listens
on `0.0.0.0:8080` inside the container. Don't override `RENDERER_BIND` with the LAN
example's `127.0.0.1` or Northflank won't reach it.

## 2. Set runtime secrets

Generate a dedicated key locally with `openssl rand -hex 32`. Save it for the board.
Add these as [runtime variables](https://northflank.com/docs/v1/application/run/inject-runtime-variables)
on this service, **not build arguments**. Enter the values without shell quotes.

| Variable | Value |
| --- | --- |
| `RENDERER_API_KEY` | **Required.** The 64 hex characters only, without `Bearer ` |
| `CALENDAR_ICS_URL` | Optional private feed URL(s), comma-separated. Omit to test with demo events. |
| `TFL_APP_KEY` | Optional TfL key |

For stops, commute hours and weather coordinates, see [the other settings](../renderer/.env.example).
Never upload `secrets.yaml`, Wi-Fi credentials or `epaper_api_key`. Northflank
[encrypts secrets at rest](https://northflank.com/docs/v1/application/secure/manage-encryption),
but the running service can read them. Only deploy code you trust.

Create the service and wait for the first deployment. Northflank [handles TLS](https://northflank.com/docs/v1/application/network/networking-on-northflank)
at its public endpoint. Leave port-level Basic Auth off: the renderer needs the
`Authorization` header for its Bearer token. A [TCP check](https://northflank.com/docs/v1/application/observe/configure-health-checks)
tests the listener without a key; an unauthenticated HTTP check on `/healthz` will fail.

## 3. Verify HTTPS and authentication

Copy the public **HTTPS** origin from the service, without a trailing slash or
`:8080`. Replace the example below with your actual hostname. In Bash:

```bash
origin=https://your-service.code.run
curl -sS -o /dev/null -w '%{http_code}\n' "$origin/healthz"  # expect 401
```

Confirm the hostname and `401` before sending the key. This reads it without
putting it in shell history or the curl command line:

```bash
(
  read -rs -p 'Renderer API key: ' key
  printf '\n'
  printf 'Authorization: Bearer %s\n' "$key" | curl -fsS -H @- "$origin/healthz"
)
```

Expect a JSON response. If you started with demo events, you can now add your
private feeds and redeploy. A `401` with the key usually means the raw key and
header don't match. For a `502` or `503`, check the service logs, bind address,
port and readiness check.

## 4. Connect the board

Follow [Flash the board](../README.md#3-flash-the-board). In your local `secrets.yaml`,
use the same hostname and key you verified above:

```yaml
dashboard_url: "https://your-service.code.run/dashboard_200x200.png"
dashboard_authorization: "Bearer <your 64 hex characters>"
```

Create `local/` if necessary and add this line to `local/settings.yaml`:

```yaml
dashboard_authorization: !secret dashboard_authorization
```

[Flash the firmware](../README.md#install-the-firmware). Use the final HTTPS URL:
the board won't send the key over HTTP or follow redirects with it enabled.

For [multiple displays](../README.md#multiple-displays), give each board a unique
ESPHome name. They can use the same HTTPS URL and renderer API key. Preserve the
`X-Device-ID` header if you add another proxy in front of Northflank.

## Updates

With continuous integration and deployment enabled, pushes to the selected branch
rebuild and deploy the renderer without replacing runtime settings. If using a fork,
review and merge upstream changes into that branch first. To rotate the key, update
the runtime secret and redeploy, then update `secrets.yaml` and reflash. Cloud
deployments never flash the ESP32.
