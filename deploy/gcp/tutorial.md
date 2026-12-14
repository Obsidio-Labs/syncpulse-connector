# Install the SyncPulse Connector

This installs the connector in **your own** Google Cloud project. It takes about 15 minutes
and costs about **$20–21 a month**. Nothing switches on your ad platforms: the connector
starts in **DRY RUN**, and going live is done together with Obsidio.

## Pick your project

Use the project the connector will live in. Billing must be on. Set it for this session:
replace `PASTE_YOUR_PROJECT_ID_HERE` with your project id (keep the quotes), then run it.

```sh
export PROJECT="PASTE_YOUR_PROJECT_ID_HERE"
```

## Get the release details

Open the connector's Releases page on GitHub,
<https://github.com/Obsidio-Labs/syncpulse-connector/releases>, and pick the newest release.
At the top of its notes, under **"Release details for Cloud Shell"**, are three lines that
set the **version** and the two image **digests** (they start with `sha256:`). Copy all three
and paste them here as they are; nothing to fill in. Your Obsidio contact can send you the
same three lines. They look like this (with real values in place of the words in capitals):

```
export VERSION="X.Y.Z"
export CONNECTOR_DIGEST="sha256:CONNECTOR_DIGEST_FROM_THE_RELEASE_NOTES"
export PROXY_DIGEST="sha256:PROXY_DIGEST_FROM_THE_RELEASE_NOTES"
```

If you pasted this example instead of the real lines, the install stops at once and says so:
nothing is changed.

## Preview (optional)

This shows every change the install would make, and makes none:

```sh
./deploy/gcp/install.sh --project="$PROJECT" --version="$VERSION" --connector-digest="$CONNECTOR_DIGEST" --proxy-digest="$PROXY_DIGEST" --dry-run
```

## Install

```sh
./deploy/gcp/install.sh --project="$PROJECT" --version="$VERSION" --connector-digest="$CONNECTOR_DIGEST" --proxy-digest="$PROXY_DIGEST"
```

This is one line: paste it as it is. Type the project id when asked. The script checks the
release signatures before it deploys anything. To let colleagues in at the same time, add
` --allow=user:name@example.com,group:team@example.com` at the end of the line.

When it finishes, copy the **connector address** (it ends in `.run.app`) and the **setup
token** (it starts with `obs_setup_`; it is a password: don't share it).

## Open the connector

Open the address in your browser, sign in with your Google account, enter the setup token,
and choose the connector's admin password. Then continue with **SETUP.md section 4**.

Something not right? `./deploy/gcp/status.sh --project="$PROJECT"` shows the state, and
`deploy/gcp/README.md` has a troubleshooting table.

## Later

- **Operating-system updates**, about once a month (the connector page reminds you):
  `./deploy/gcp/update.sh --project="$PROJECT" --os-only`. It waits until no window is open.
- **Going live** is done together with Obsidio, during the go-live call, with
  `./deploy/gcp/mode.sh` (SETUP.md section 10).
