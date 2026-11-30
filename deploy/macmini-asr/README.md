# Macmini ASR host controller

Run this service on the Linux Docker host (`mint`). It listens on `172.23.0.1:8790`, the host gateway for `open-webui_default`. The Open WebUI backend uses `ASR_CONTROLLER_URL=http://172.23.0.1:8790` and the same `ASR_CONTROLLER_TOKEN` as the host service. Keep the token in host and backend secret configuration. Keep the Docker socket on the host.

The controller operates the existing `macmini-asr` container with `/usr/bin/docker` over `/var/run/docker.sock`. It reads Docker's existing health check and relies on the existing `unless-stopped` policy for reboot persistence. Docker restores an enabled container after reboot and leaves a manually stopped container off. Starting the controller only opens its HTTP listener. systemd waits for Docker and retries failed binds every three seconds while the bridge is coming up.

## HTTP contract

All requests require `Authorization: Bearer <ASR_CONTROLLER_TOKEN>`. Send the exact path and method with an empty request body.

| Method and path | Behavior |
| --- | --- |
| `GET /status` | Reads Docker state or immediately returns the active operation's `starting` or `stopping` state. |
| `POST /start` | Starts a stopped container and waits for Docker to report it healthy. One monotonic 60-second budget covers inspection, start, and health polling. On timeout it returns HTTP 504 with `state: "starting"` and a Chinese `detail`. |
| `POST /stop` | Stops the container with `docker stop -t 15 macmini-asr`. An already stopped container succeeds immediately. |

State replies contain `state`, `healthy`, and `since`. `since` is a UTC ISO 8601 timestamp for the controller's first observation of the current state or the start of an active operation. Docker errors use `state: "unknown"`, `healthy: false`, `since: null`, and a fixed `detail`. A duplicate in-flight action returns the current transition. A conflicting action returns 409. After an action times out, use `GET /status` to observe the current Docker state.

## Install on the Docker host

Check the bridge, Docker socket group, and existing container from the host before installation.

```sh
sudo /usr/bin/docker network inspect --format '{{(index .IPAM.Config 0).Gateway}}' open-webui_default
stat -c '%A %U:%G' /var/run/docker.sock
sudo /usr/bin/docker container inspect --format '{{.State.Status}} {{.State.Health.Status}} {{.HostConfig.RestartPolicy.Name}}' macmini-asr
```

From the backend repository root on the host, install the controller and generate a token for a new installation. The token command preserves an existing environment file.

```sh
sudo install -d -m 0755 /usr/local/libexec/macmini-asr
sudo install -d -m 0700 /etc/macmini-asr
sudo install -o root -g root -m 0644 deploy/macmini-asr/controller.py /usr/local/libexec/macmini-asr/controller.py
sudo install -o root -g root -m 0644 deploy/macmini-asr/macmini-asr-controller.service /etc/systemd/system/macmini-asr-controller.service
sudo sh -c 'set -eC; umask 077; token=$(openssl rand -hex 32); printf "ASR_CONTROLLER_TOKEN=%s\n" "$token" > /etc/macmini-asr/controller.env'
sudo systemd-analyze verify /etc/systemd/system/macmini-asr-controller.service
sudo systemctl daemon-reload
sudo systemctl enable --now macmini-asr-controller.service
```

Set the backend's two environment variables using your existing secret configuration. For a Compose deployment, the accompanying `compose.controller.example.yml` supplies a service-level `env_file`; keep `/etc/macmini-asr/controller.env` root-readable only and run Compose with an account that can read it. Do not print the resolved Compose environment. The systemd service runs under a dynamic user with the `docker` supplementary group, which grants access to the host daemon.

## Build the Open WebUI image

1. Merge the frontend change and run its `frontend.yml` release workflow on `main`. It rebuilds the SvelteKit frontend and publishes the verified `frontend-<sha>` bundle.
2. Run the backend's `frontend-sync.yml` on `main` to update `frontend.lock.json` to that bundle. Confirm the synced lock names the expected frontend source commit; `backend.yml` uses the pinned bundle for `/app/build` and publishes the image after smoke checks.
3. On mint, identify and retain the currently running image for rollback. Recreate only the `open-webui` service with the verified backend image and the controller environment. Check the container health and `/_app/version.json`, then open **Admin → Settings → Audio** and verify the controller status. The existing `macmini-asr` container and the STT settings can be used as configured.

## Verify

Run the dedicated tests from the backend repository root. The tests use real HTTP requests on loopback and mock Docker.

```sh
python3 -B -m unittest discover -s deploy/macmini-asr -v
```

On the host after installation, confirm the fixed listener, rejected anonymous access, and authenticated status. These checks leave the gateway in its current state.

```sh
sudo systemctl is-active macmini-asr-controller.service
sudo ss -ltn 'sport = :8790'
curl --silent --output /dev/null --write-out '%{http_code}\n' http://172.23.0.1:8790/status
sudo sh -c 'set -e; . /etc/macmini-asr/controller.env; printf "header = \"Authorization: Bearer %s\"\n" "$ASR_CONTROLLER_TOKEN" | curl --disable --fail --silent --show-error --config - http://172.23.0.1:8790/status'
sudo journalctl -u macmini-asr-controller.service -n 30 --no-pager
```
