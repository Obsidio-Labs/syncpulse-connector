# Running the connector with Docker (developers and testing only)

> **Not the customer install.** Agencies install the connector in their own Google Cloud
> project ([SETUP.md §3A](../SETUP.md#3a-google-cloud-the-customer-install)) and never need
> Docker. This page is for developers and for testing: the computer must stay on, the
> connector's page opens on that computer only, and the network firewall layer of the Google
> Cloud install doesn't exist here (only the connector's own egress allowlist applies).

Everything after the install (setup token, admin password, feed key, auth slots, mapping,
DRY RUN) works as in [SETUP.md](../SETUP.md) from section 4 on.

## Install

You need **Docker Desktop** (Windows or Mac) or **Docker Engine** (Linux), installed and
running. You receive one folder, `syncpulse-connector-<version>` (or a `.zip` to unzip), with:

- `syncpulse-connector-<version>.tar`: the connector;
- `docker-compose.yml`: how to run it;
- `SETUP.pdf`: the setup guide.

Open a terminal **in that folder** (every command below must run from inside it), then:

1. Load the connector (once, and again for each new version):

   ```
   docker load -i syncpulse-connector-<version>.tar
   ```

2. Start it:

   ```
   docker compose up -d
   ```

   It starts again on its own when the computer restarts. To stop it:
   `docker compose down` (your data is kept). To see what it's doing:
   `docker compose logs -f` (Ctrl+C stops watching; the connector keeps running).
3. Find the **setup token**, which you need once, on the first page:

   ```
   docker compose exec syncpulse-connector cat /data/store/setup_token
   ```

   (It is also printed in `docker compose logs`, in a box titled **SETUP TOKEN**.)
4. Open **http://localhost:8181** on the same computer and continue with
   [SETUP.md section 4](../SETUP.md#4-first-visit-setup-token-and-admin-password).

The page opens on this computer only. Don't change the `127.0.0.1:8181:8181` line in
`docker-compose.yml`: without `127.0.0.1` the page would be open to your whole network.

**Which Google sign-in type to choose (SETUP.md section 7.1):** **Desktop app**.

The repository's `docker-compose.yml` uses a locally built image (`docker build -t
syncpulse-connector:<version> .`). Each public release also publishes a `docker-compose.yml`
that pins the signed image by digest, and an air-gapped `.tar` with its own compose file.

## Backups and upgrades

All state lives in **one Docker volume called `obsidio-data`**. It survives restarts and
upgrades. Back it up from the connector's folder:

```
docker run --rm -v obsidio-data:/data -v "$(pwd)":/backup alpine tar czf /backup/obsidio-data-backup.tar.gz -C /data .
```

(In Windows PowerShell, write `"${PWD}"` instead of `"$(pwd)"`.)

A backup contains your logins together with the key that decrypts them. Keep it as safe as the
logins themselves.

**Upgrading:** `docker load -i` the new `.tar`, then `docker compose up -d`.

## Troubleshooting

| Message or symptom | Likely cause | Fix |
|---|---|---|
| Can't open http://localhost:8181 | The connector isn't running. | `docker compose ps`, then `docker compose logs`. |
| "repository does not exist" | The command ran outside the connector's folder. | Open the terminal in the folder with `docker-compose.yml`. |
| "Another agent is already running" (exit code 3) | A second copy was started. | `docker compose down`, then `docker compose up -d`. |

## Checking the network traffic

Capture DNS queries and TLS server names from the container's own network namespace, for
example over 24 hours:

```
docker run --rm --net container:syncpulse-connector nicolaka/netshoot:v0.15 \
  tcpdump -n -i any port 53
docker run --rm --net container:syncpulse-connector nicolaka/netshoot:v0.15 \
  tshark -i any -Y tls.handshake.extensions_server_name \
    -T fields -e tls.handshake.extensions_server_name
```

Expected: only the hosts of the egress allowlist
([SETUP.md §15](../SETUP.md#egress-allowlist)) for the platforms you use (plus your proxy, if
you set one). `nicolaka/netshoot` is one public troubleshooting image; any image with
`tcpdump` / `tshark` works. Both commands print "Promiscuous mode not supported on the "any"
device" first: that is normal. If you capture everything (not just port 53), note that `tshark`
itself tries `127.0.0.1:5037` once when it starts (Wireshark's Android plug-in looking for a
local debug bridge); that connection is the capture tool's, not the connector's.
