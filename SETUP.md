# SyncPulse Connector: Setup Guide

This guide takes you from nothing to a working connector, step by step. You don't need to be
technical. Where a step needs someone with admin access to your Google Cloud, Google Ads,
Meta or TikTok accounts, the guide says so.

**How long it takes:** about an hour of your time, plus waiting for Google and TikTok to
approve two things (section 1). Start those first.

---

## Contents

1. [Before you start](#1-before-you-start)
2. [What the connector is, and what it can and can't do](#2-what-the-connector-is-and-what-it-can-and-cant-do)
3. [Install it](#3-install-it): in your own Google Cloud project
4. [First visit: setup token and admin password](#4-first-visit-setup-token-and-admin-password)
5. [Feed key](#5-feed-key)
6. [The Setup checklist](#6-the-setup-checklist)
7. [Connect your ad platforms (auth slots)](#7-connect-your-ad-platforms-auth-slots)
8. [Map your campaigns](#8-map-your-campaigns)
9. [Metric sharing (optional)](#9-metric-sharing-optional)
10. [DRY RUN: check before anything switches](#10-dry-run-check-before-anything-switches)
11. [Watch it work: dashboard, Live Monitor, activity log](#11-watch-it-work)
12. [Settings](#12-settings)
13. [Backups and upgrades](#13-backups-and-upgrades)
14. [Troubleshooting](#14-troubleshooting)
15. [For your IT contact](#15-for-your-it-contact)

---

## 1. Before you start

You need:

| What | Where it comes from | Lead time |
|---|---|---|
| Your **feed key** (it starts with `obs_feed_`) | Your Obsidio contact | none |
| A **Google Cloud project** with billing turned on | Your company's Google Cloud admin | usually none |
| For **Google Ads**: **Explorer** API access for your Google Cloud project (busy agencies: **Basic** too) | Google Cloud console (section 7.1) | Explorer usually minutes; Basic days |
| For **TikTok**: an approved **developer app** | TikTok API for Business portal (section 7.4) | **several working days: apply first** |
| For **Meta**: admin access to your business portfolio, and a Meta developer account | You (section 7.3) | minutes |
| For **DV360**: a DV360 user with the Standard role on your advertisers | Your DV360 admin (section 7.2) | depends on your admin |

Only set up the platforms you actually use. Section 7 starts with the same list, platform by
platform, and shows how to work out your connector's sign-in addresses before you install.

> **Start the slow step today.** TikTok's app review can take several days. Ask for Google
> Ads API access early too: it is usually approved within minutes, but not always.

---

## 2. What the connector is, and what it can and can't do

The SyncPulse Connector (the software of SyncPulse Agency Edition) is a small program that
runs **in your own Google Cloud project**. When one of your TV spots airs, Obsidio tells the connector "a window is open until
20:47". The connector then switches **the ad-platform
campaigns you chose** on (or off) until that time, and puts everything back afterwards.

- **Obsidio decides *when*** (from what it detects on TV).
- **You decide *what*** (which campaigns switch on during a window, which pause).

**It can:**

- read your Google Ads, Meta, DV360 and TikTok campaigns (names and on/off status) with the
  logins you give it;
- switch the campaigns you mapped on and off during windows, and back afterwards, even if the
  connection to Obsidio drops or the connector restarts;
- show you, in its own web page, everything it received and did, and export that record.

**It can't, and never does:**

- send your logins, account IDs or your campaign mapping to Obsidio. They stay in an
  encrypted store on the connector's own disk;
- take instructions from Obsidio about *which* campaigns to switch. Obsidio can only say
  "a window for campaign X is open until …". It cannot add campaigns, change your settings or
  read your accounts;
- switch anything because the connection went quiet. Silence changes nothing;
- change budgets, bids, targeting or ads. It only turns the mapped campaigns (DV360:
  insertion orders) on and off;
- share your campaign numbers with Obsidio unless you tick them and confirm, campaign by
  campaign (section 9). Even then it sends only daily counts and cost, never rates, budgets
  or bids.

It starts in **DRY RUN**: it shows what it *would* switch, and switches nothing (section 10).

For your IT, security and legal reviewers: [docs/TRANSPARENCY.md](docs/TRANSPARENCY.md)
describes what the connector can and can't do, what leaves your cloud, and how to check each
point yourself.

---

## 3. Install it

The connector runs on a small virtual machine in your own Google Cloud project, installed by a
script in Cloud Shell (nothing to install on your computer). You and your colleagues open its
page from anywhere, after signing in with your Google account. About **$20–21 per month** in
Google Cloud charges.

(Developers and testers can also run it with Docker on a computer: see
[docs/docker.md](docs/docker.md). That is not the customer install.)

### 3A. Google Cloud: the customer install

The connector is installed **in your own Google Cloud project** by a script that runs in
**Cloud Shell**, Google's terminal in the browser. You install nothing on your computer.
About 15 minutes.

**What it creates in your project** (every name starts with `syncpulse-`; every item is
labelled `app=syncpulse-connector`, so it is easy to find on your bill and to remove):

- a small virtual machine that runs the connector. It has **no public internet address**:
  no one can reach it directly from the internet;
- a secure entrance in front of it (a Cloud Run service protected by Google's
  **Identity-Aware Proxy**, IAP). Only the Google accounts you allow can open the page, and
  they still need the connector's own admin password after that;
- outbound internet access for the machine through a **firewall that lets it reach only
  Obsidio and the ad platforms** (the list in [section 15](#egress-allowlist)); everything
  else is blocked and logged;
- its own image registry, holding the connector exactly as Obsidio signed it;
- a data disk with **daily snapshots** (kept 7 days).

It changes nothing else in your project and nothing at your organisation level. Its two
service accounts have no project roles.

**Cost:** about **$20–21 a month** (measured on a test install, December 2026): the machine
about $13.50, its outbound access (Cloud NAT address and gateway) about $4.70, the two disks
about $2, the two private DNS zones $0.40. The secure entrance (it sleeps when unused), the
image registry, snapshots, the firewall's traffic inspection and its logs came to $0.00.


**Steps:**

1. In the Google Cloud console, pick (or create) the project the connector will live in.
   Billing must be on. You need the **Owner** role on it (or ask your IT team to run step 3).
2. Have the release details at hand: open the connector's **Releases** page on GitHub
   (<https://github.com/Obsidio-Labs/syncpulse-connector/releases>), pick the newest release,
   and find **"Release details for Cloud Shell"** at the top of its notes: three lines that
   set the **version** and the two image **digests** (they start with `sha256:`). Your Obsidio
   contact can send you the same three lines.
3. Click **Open in Cloud Shell**:

   [![Open in Cloud Shell](https://gstatic.com/cloudssh/images/open-btn.svg)](https://shell.cloud.google.com/cloudshell/editor?cloudshell_git_repo=https%3A%2F%2Fgithub.com%2FObsidio-Labs%2Fsyncpulse-connector&cloudshell_tutorial=deploy%2Fgcp%2Ftutorial.md)

   Cloud Shell opens with the connector's files and a short tutorial on the right. Follow it.
   In short: set your project (put your project id between the quotes), paste the three lines
   from the release notes, then run the install. Each is one line; paste them as they are:

   ```
   export PROJECT="PASTE_YOUR_PROJECT_ID_HERE"
   ```

   ```
   ./deploy/gcp/install.sh --project="$PROJECT" --version="$VERSION" --connector-digest="$CONNECTOR_DIGEST" --proxy-digest="$PROXY_DIGEST"
   ```

   Add ` --dry-run` at the end of the install line first if you want to see every change
   before it is made. Type your project id when asked. The script **checks Obsidio's signature on both images before it deploys
   anything** (see "Verify before you deploy" below); if a check fails, it stops.
4. When it finishes it shows the connector's **address** (it ends in your project number +
   `.run.app`) and the one-time **setup token** (it starts with `obs_setup_`; it is a
   password: don't share it). Copy both somewhere safe. Cloud Run also shows a second,
   shorter address; the connector answers only to the one the script prints.
5. **Allow your colleagues in.** The script gives you access. For others, add
   `--allow=user:name@example.com,group:team@example.com` when you run it (running it again is
   safe: it only adds what is missing), or in the console open **Security →
   Identity-Aware Proxy**, find the `syncpulse-ui` service, and give each person (or a Google
   group) the role **IAP-secured Web App User**.
6. Open the address in your browser. Google asks you to sign in; then the connector's own page
   opens. Continue with [section 4](#4-first-visit-setup-token-and-admin-password).

**What stays with you** (the script can't do these for you):

1. **Billing** on the project (step 1).
2. **Who may open the connector** after the install: the IAP access list (step 5).
3. **Google sign-in for Google Ads or DV360**, only if you use them: create a **Web
   application** OAuth client in your project (Google Auth Platform → Clients) with the
   redirect URI the script prints (`<address>/oauth/google/callback`); see
   [section 7.1](#71-google-ads). Google Ads also needs API access (Explorer) on that project.
4. **The Meta system user or the TikTok app**, in those platforms (section 7).
5. **Going live** (switching DRY RUN off) is done together with Obsidio during your pilot
   (section 10). The install always starts in DRY RUN.

**Verify before you deploy (optional, 2 minutes).** Every connector release is signed by
Obsidio's public build pipeline. The install script checks that signature itself and installs
the connector **by digest** (a fingerprint of the exact image) only. You, or your IT team, can
check the same thing yourselves in **Cloud Shell** before running anything:

1. In the Google Cloud console, click **Activate Cloud Shell** (the `>_` icon, top right).
2. Download the signature checker (`cosign`, an open-source Sigstore tool) into a temporary
   folder and check its fingerprint. Paste:

   ```
   cd "$(mktemp -d)"
   curl -fsSLo cosign https://github.com/sigstore/cosign/releases/download/v3.1.4/cosign-linux-amd64
   echo "424e2c97d0b45fd7a6b608a87f090f35633f4c23ece5f092d48bba11aaf4bbfa  cosign" | sha256sum -c
   chmod +x cosign
   ```

   The third line must print `cosign: OK`.
3. Paste the three lines from the release notes ("Release details for Cloud Shell"), then
   check both images. Each command is one line:

   ```
   ./cosign verify "ghcr.io/obsidio-labs/syncpulse-connector@$CONNECTOR_DIGEST" --certificate-identity "https://github.com/Obsidio-Labs/syncpulse-connector/.github/workflows/release.yml@refs/tags/v$VERSION" --certificate-oidc-issuer https://token.actions.githubusercontent.com
   ```

   ```
   ./cosign verify "ghcr.io/obsidio-labs/syncpulse-connector-ui-proxy@$PROXY_DIGEST" --certificate-identity "https://github.com/Obsidio-Labs/syncpulse-connector/.github/workflows/release.yml@refs/tags/v$VERSION" --certificate-oidc-issuer https://token.actions.githubusercontent.com
   ```

   **Pass:** it lists the checks it performed and prints the signed image details.
   **Fail:** any error (for example `no signatures found` or `no matching signatures`):
   don't deploy, and contact Obsidio. The release notes list the same commands with the
   values filled in.
4. Optional: the list of every software package inside the image (an SBOM) and the build
   provenance (which workflow built it, from which commit) are signed too. In the first
   command, replace `verify` with `verify-attestation --type spdxjson` (the package list) or
   with `verify-attestation --type slsaprovenance1` (the provenance).


**Updating** to a new release: in Cloud Shell, from the connector's folder, paste the new
release's three "Release details for Cloud Shell" lines, then (one line)
`./deploy/gcp/update.sh --project="$PROJECT" --version="$VERSION" --connector-digest="$CONNECTOR_DIGEST" --proxy-digest="$PROXY_DIGEST"`.
It snapshots the data disk first, keeps all your data, and **waits until no window is open**
before it restarts the connector (it never interrupts a window's restore). In the same restart
it also moves the machine to Google's newest Container-Optimized OS image, if there is one.
It keeps the mode (DRY RUN or live). A restart signs everyone out of the connector page.

The commands below run in Cloud Shell from the connector's folder, with `PROJECT` set as in
step 3 (`export PROJECT="PASTE_YOUR_PROJECT_ID_HERE"`, with your project id between the
quotes).

**Operating-system updates** (about once a month): `./deploy/gcp/update.sh --project="$PROJECT" --os-only`.
It keeps the connector's release and data, waits until no window is open, snapshots the data
disk, gives the machine a new boot disk made from the newest Container-Optimized OS image
(the data disk, the internal address and the machine's labels and service account stay), and
restarts it. If the connector doesn't come up healthy on the new image, the script puts the
previous boot disk back by itself. When the image is already the newest, it still restarts
once, to record the check. The connector page shows a notice when the last update or check
is more than 30 days old. The OS's own automatic updates stay off on purpose: they restart
the machine at a time of their choosing, which could be in the middle of a window.

**Removing it:** `./deploy/gcp/uninstall.sh --project="$PROJECT"`. It removes only what the install
created, waits until no window is open, and **keeps the data disk and its snapshots** (about
$2 a month) so a later install picks up where you left off. `--delete-data` removes them too,
after you type a confirmation.

**Checking it:** `./deploy/gcp/status.sh --project="$PROJECT"` (changes nothing). It shows the mode
(DRY RUN or live), the operating-system image with its age, and Google's newest image.

**Going back to a snapshot:** `./deploy/gcp/restore.sh --project="$PROJECT"` (section 13).

**If the address doesn't open** (fallback: Cloud Shell). You can always reach the connector
through Google Cloud Shell, at no cost:

1. In the Google Cloud console, click **Activate Cloud Shell** (the `>_` icon, top right).
2. Paste these two lines and press Enter (put your project id between the quotes; the zone
   is `europe-west1-b` unless you chose another region):

   ```
   export PROJECT="PASTE_YOUR_PROJECT_ID_HERE"
   gcloud compute start-iap-tunnel syncpulse-connector 8181 --local-host-port=localhost:8080 --zone=europe-west1-b --project="$PROJECT"
   ```

   Leave it running.
3. Click **Web preview** (the eye-shaped icon in Cloud Shell) → **Preview on port 8080**.
   The connector's page opens in a new tab.

Your Google account needs the role **IAP-secured Tunnel User** for this (project owners have
it).

**Which Google sign-in type to choose later (section 7.1):** with the `.run.app` address,
choose **Web application**. Through Cloud Shell, choose **Desktop app**.

How the scripts work, the firewall rules and troubleshooting: `deploy/gcp/README.md`.

---

## 4. First visit: setup token and admin password

The first page asks you to create the **admin password**: the one password that opens the
connector's page. Choose a long one (at least 12 characters) and keep it in your password
manager. It can't be recovered (section 14).

The page also asks for the **setup token** (`obs_setup_…`) from section 3. It proves that the
person creating the password is the person who installed the connector. It works once, and
is deleted when the password is saved.

> **Why a token?** The page can be reached from more than one computer, so someone else
> could in theory get to it first. The token stops them.

After this you sign in with the admin password. A session ends after 2 hours without
activity, and always 12 hours after you signed in.

---

## 5. Feed key

Paste the `obs_feed_…` key from your Obsidio contact and click **Check and save key**. The
connector checks the key with Obsidio, then tells you how many campaigns Obsidio has
registered for you.

- **"The feed could not be reached"**: the connector can't get to the internet (a proxy or
  firewall). You may save the key anyway and fix the network after; the dashboard shows when
  the connection works.
- **"The feed rejected the key"**: check you pasted the whole key. If it still fails, ask
  your Obsidio contact for a new one.

The connector connects straight away; there is nothing to restart.

---

## 6. The Setup checklist

Open **Setup** in the menu at any time. It lists what is done and what to do next, with a
link for each step:

1. Admin password set
2. Feed key saved and connected
3. A working auth slot for each platform you use (section 7)
4. Every registered campaign mapped (section 8)
5. DRY RUN explained (section 10)

At the bottom, **Go-live checks** lists what should be true before going live (section 10).

---

## 7. Connect your ad platforms (auth slots)

An **auth slot** is one saved login for one platform: for example "our Google Ads manager
account" or "our Meta Business". You can have several per platform.

**Every login is your own.** You connect each platform **from your own connector**, with your
organisation's own app or client: an OAuth client in your own Google Cloud project (Google Ads,
DV360), your own Meta app and system user, your own TikTok developer app. Obsidio never
creates, sees or holds any of them. The tokens stay in the connector's encrypted store in your
Google Cloud project, and the connector sends them only to the platform they belong to.

**What you don't need to do:** use Google's OAuth Playground, copy a refresh token, or make a
token in TikTok's tools. You normally don't look up account IDs either: the connector signs in
itself, then **lists your accounts and campaigns** for you to pick (section 8).

### Request these first (lead times)

Some platforms review your request before you can connect. Start these on day one, for the
platforms you use:

| Platform | What to request in advance | Where | Typical wait |
|---|---|---|---|
| Google Ads | **Explorer** API access for your Google Cloud project (7.1 a) | Google Cloud console → Google Ads API Overview | usually minutes (automatic), sometimes longer |
| Google Ads, busy agencies | **Basic** API access, after Explorer (7.1 a) | the same page; needs Google's brand verification of the project first | days |
| TikTok | developer registration and **your own developer app** (7.4) | TikTok API for Business portal | **several working days, sometimes longer: apply first** |
| Meta | a **Meta developer account** and a **Business app** (7.3) | developers.facebook.com | minutes |
| DV360 | a **Standard** (or Admin) user role on your advertisers for the Google account that will sign in (7.2) | your DV360 administrator | depends on your administrator |

**Your connector's address, before you install.** Google (Web application client) and TikTok
want the exact address the connector receives sign-ins on. You can work it out before you
install, so the TikTok app review can start straight away. With the default install it is:

```
https://syncpulse-ui-<project number>.europe-west1.run.app
```

`<project number>` is the **project number** (digits only, not the project ID) shown on the
Google Cloud console's project **Dashboard** under **Project info**. The two sign-in addresses
are then:

- Google: `https://syncpulse-ui-<project number>.europe-west1.run.app/oauth/google/callback`
- TikTok: `https://syncpulse-ui-<project number>.europe-west1.run.app/oauth/tiktok/callback`

The install prints the address and the Google one when it finishes, and each slot page shows
its own. If you installed with another region or name prefix, use what the connector shows.

### How a slot works (every platform)

1. In the connector, open **Auth**. Under **New auth slot**, choose the **Platform**, give the
   slot a **Label** you'll recognise, and click **Create slot**. The slot page opens.
2. Fill the fields and click **Save** (the platform sections below say exactly what goes in each
   field; leave the others empty).
3. **Google Ads, DV360, TikTok:** click **Sign in with Google** or **Authorise advertisers**,
   then **Continue to Google / TikTok**. Sign in there and allow the access asked for. You come
   back to the connector, which shows **sign-in complete**.
   **Meta:** you paste a token instead; the connector then shows what the token can do.
4. Open **Check access** (a link on the slot page). It only reads: it lists the accounts this
   login can reach. Nothing on the platform is changed.

Rules that apply to every slot:

- **Secrets are write-only.** Once saved, a token or secret is never shown again, not even to
  you. To replace one, type the new value. Leave a secret field empty to keep what is saved.
- **No account IDs here.** A slot is only the login. Which account to use is chosen per
  campaign, from a list, when you map it (section 8).
- **Test connection** checks the login using what you typed, without saving anything.

### 7.1 Google Ads

**Before you start:**

- [ ] The **Google Cloud project the connector is installed in**. Use it for everything below:
      Google gives Google Ads API access to the project that owns the OAuth client.
- [ ] The **Owner** or **Editor** role on that project.
- [ ] A **Google account with Standard or Admin access** to your Google Ads accounts (directly,
      or through your manager account). Read-only access can't switch campaigns. Prefer an
      account that stays with the agency: if its access ends, the connector's access ends too.
- [ ] **Explorer** access approved (step a) before you connect your real accounts.

No developer token, no Google Ads manager (MCC) account and no account IDs are needed for these
steps.

**a) API access (do this first).**

1. In the Google Cloud console, select the connector's project. Open **APIs & Services →
   Library**, search for **Google Ads API**, and click **Enable**. The project now has **Test**
   access, which reaches Google Ads **test accounts only**: your real accounts are refused.
2. Open the **Google Ads API Overview** page (console.cloud.google.com/google/ads-apis/overview)
   of the same project. Expand **Upgrade access level** and **Apply for access** to
   **Explorer**. Explorer works with your real accounts, up to 2,880 operations a day. Google
   usually approves it automatically, often within minutes. Right after an upgrade, Google can
   still answer "Test access" for a while: wait, then try again (section 14 has the known
   cases).
3. **Busy agency? Apply for Basic too, early.** Basic allows 15,000 operations a day. Each
   switch and each check of a campaign is an operation; the connector keeps its daily-figure
   reads under 2,000 a day so switching always has room, but many accounts with many windows a
   day can still reach Explorer's limit. Basic needs Explorer first and **brand verification**
   of the project (in **Google Auth Platform → Branding**), and Google's review takes days.

> **Developer tokens.** Google retired Google Ads developer tokens on 9 September 2026. **Leave
> the slot's "Developer token (legacy, optional)" field blank.** It is there only for companies
> that still use a token from before; the connector sends it only when it is filled. If Google
> ever rejects a stored token, tick **Remove the stored value** under the field and Save.

**b) The OAuth consent screen (once per project).** This is the page Google shows when someone
signs in.

1. In the same project, open **Google Auth Platform**. If it says so, click **Get started**.
   Fill **App name** (for example "SyncPulse Connector") and **User support email**.
2. Under **Audience**, choose:
   - **Internal** if your company uses **Google Workspace** and everyone who signs in has an
     account in your Workspace organisation. Nothing else to do.
   - **External** otherwise. Then, on the **Audience** page, click **Publish app** so the
     publishing status is **In production**, **before anyone signs in**.

   **Why this matters:** an External app left in **Testing** loses its sign-in after **7 days**:
   the connector would then lose its Google access without warning.
3. Add a contact email and finish. You don't need to add scopes or ask Google to verify the
   app: it is only used by your own people. An External app shows a **"Google hasn't verified
   this app"** screen at sign-in. That is expected for your own internal tool: click
   **Advanced**, then **Go to (your app name)**.

**c) The OAuth client (once).**

1. In **Google Auth Platform → Clients**, click **Create client**.
2. **Application type: Web application.** Name it (for example "SyncPulse Connector").
3. Under **Authorised redirect URIs**, click **Add URI** and paste the Google address from the
   install's last lines (also shown on the connector's Google slot page), exactly:
   `https://syncpulse-ui-<project number>.europe-west1.run.app/oauth/google/callback`.
   It must match character for character: https, no slash at the end, and the address with the
   project number (not the shorter one Cloud Run also shows). Leave **Authorised JavaScript
   origins** empty.
4. Click **Create**. Copy the **Client ID** and the **Client secret** now, into your password
   manager: Google may show the secret only once. (If it is lost, add a new secret to the same
   client.)

Only if you reach the connector through the Cloud Shell fallback of section 3A instead of its
address: choose **Desktop app** as the type; it needs no redirect URI.

**d) Fill the slot and sign in.**

1. In the connector: **Auth** → **New auth slot** → Platform **Google Ads** → a label →
   **Create slot**.
2. Fill:
   - **OAuth client type:** Web application;
   - **OAuth client ID** and **OAuth client secret:** from step c;
   - leave **Developer token**, **OAuth refresh token** and **Manager (MCC) customer ID**
     empty (the sign-in fills the token; step e sets the manager).

   Click **Save**.
3. Click **Sign in with Google**, then **Continue to Google**. Choose the Google account from
   "Before you start". On the consent page **keep every permission box ticked** (Google Ads:
   read and switch campaigns): if one is unticked, the connector saves nothing and tells you
   which one is missing.
4. You come back to the connector: **Google Ads sign-in complete**. The sign-in works once, from
   the same browser, within 10 minutes; if it expired, click **Sign in with Google** again.

   > **Passkeys.** Google may ask the account to create or approve a **passkey** before it
   > shows the consent page. Do the whole sign-in in one browser, on a device that already has
   > a trusted passkey (or a security key) for that account. A new passkey can need a waiting
   > period before Google accepts it; if Google keeps asking for approval, your Google
   > Workspace administrator can help. This is Google's account security, not the connector.

**e) Check access: choose the manager account, if any.** Open **Check access**. Under **How this
sign-in reaches accounts** it lists every account the Google account can open, marked
**manager (MCC)** or **direct account**:

- If the accounts you will map sit **under a manager account**, select that manager and click
  **Use this**.
- If the Google account opens them **directly**, select **No manager: reach accounts directly**
  and click **Use this**.

Below, **Client accounts this auth can map** lists the accounts you will pick from in
section 8. An account reached another way than the slot is set to is greyed out, with the
reason. One slot uses one manager: for accounts under two different managers, create a second
slot (the same OAuth client can be used again). The list shows the accounts directly under the
manager; for an account under a sub-manager, type its ID under **Other account ID** when you
map it.

### 7.2 DV360

DV360 uses the same kind of Google sign-in as Google Ads, with its own slot.
DV360 has been tested against simulated platforms; its live check is still pending.

**Before you start:**

- [ ] In the connector's Google Cloud project (**APIs & Services → Library**), enable the
      **Display & Video 360 API** and the **DoubleClick Bid Manager API**.
- [ ] The consent screen and OAuth client from **7.1 b and c**. You can use the **same OAuth
      client** for both platforms (no Google Ads API access step is needed for DV360).
- [ ] A **Google account that is a DV360 user with the Standard (or Admin) role** on your
      advertisers. Read only and reporting roles can't switch insertion orders, and a Google Ads
      permission does not give DV360 access. Your DV360 administrator grants the role.

**Steps:**

1. **Auth** → **New auth slot** → Platform **DV360** → a label → **Create slot**.
2. Fill **OAuth client type** (Web application), **OAuth client ID** and **OAuth client
   secret**. Leave **OAuth refresh token** empty. **Partner ID** is optional: fill it only to
   list the advertisers of one partner. Click **Save**.
3. Click **Sign in with Google** → **Continue to Google**, sign in with the account above, and
   keep **both** permissions ticked: one reads and switches insertion orders, the other reads
   reports for the daily figures.
4. Open **Check access**: it lists the advertisers you will pick from in section 8.

### 7.3 Meta (Facebook and Instagram ads)

Meta uses a **system user**: a login that belongs to your business portfolio, not to a person,
with a token that doesn't expire.

**Before you start:**

- [ ] You are an **admin of the business portfolio** (Meta Business Suite) that owns the ad
      accounts, or that they are shared with.
- [ ] A **Meta developer account** for yourself: at **developers.facebook.com**, click **Get
      started** and follow the steps (a few minutes).
- [ ] No App Review is needed: the app's default access is enough for your business's own ad
      accounts. Meta may ask you to verify your business.

**Part 1: create your app.**

1. At **developers.facebook.com**, open **My Apps** → **Create app**.
2. Give it a name (for example "SyncPulse Connector"). If Meta asks for a use case, choose
   **Other**; for the app type choose **Business**.
3. Connect it to the **business portfolio that owns the ad accounts**, and create it.
4. In the app's dashboard, **Add product** → **Marketing API** → **Set up**.

The connector doesn't ask for the app's ID or secret: it needs only the token from Part 4.

**Part 2: create the system user.**

1. Open **Meta Business Suite → Settings** (Business settings) → **Users → System users** →
   **Add**.
2. Name it (for example "SyncPulse Connector") and choose the role **Employee**, not Admin.
   **Why:** an Employee system user reaches only what you assign to it; Meta advises keeping
   Admin system users for administration.

If Meta won't let you add one: a business can have only a few system users (with the app's
default access, one plus one admin system user). You can use an existing Employee system user
instead, and give it the access in Part 3.

**Part 3: give the system user its access.** Select the system user, then **Add assets** (or
**Assign assets**):

1. **Apps** → your app from Part 1 → **Manage app** (full control). The system user needs the
   app to make a token for it.
2. **Ad accounts** → every ad account the connector will switch → turn on **Manage campaigns**
   (keep **View performance** on: the daily figures need it). Full control of the ad account is
   not needed.

**This step is easy to miss:** without the ad accounts assigned, the token works but the
connector sees **no ad accounts** at all.

**Part 4: generate the token.**

1. Still on the system user, click **Generate new token** (or **Generate token**).
2. Choose **your app from Part 1**.
3. **Token expiration: Never.**
4. Tick exactly **`ads_management`** (switch campaigns) and **`ads_read`** (read campaigns and
   daily figures). `business_management` is not needed.
5. **Generate**, and copy the token (it starts with `EAA`). Meta shows it once; paste it
   straight into the connector and don't send it by email or chat.

**Part 5: paste it into the connector.**

1. **Auth** → **New auth slot** → Platform **Meta** → a label → **Create slot**.
2. Paste the token into **System-user access token** and click **Save**.
3. **Check access** opens by itself. It shows the system user's name and the token's
   permissions, warns you if `ads_management` is missing (then the connector can read but not
   switch), and lists the ad accounts you will pick from in section 8. An empty list means
   Part 3 step 2 is missing: assign the ad accounts, then click **Refresh**.

The token doesn't expire, but it stops working if the app, the system user or its access is
removed. Then generate a new one and paste it into the same slot.

### 7.4 TikTok

You use your **own** TikTok developer app (free). Obsidio never sees it. The connector signs in
with it from your connector: no test redirect address on your computer and no hand-made tokens.

**Before you start:**

- [ ] A **TikTok for Business** login with **Admin** or **Operator** access to the advertiser
      accounts the connector will switch (Analyst access can't switch campaigns).
- [ ] **Your connector's TikTok address** ("Request these first", above):
      `https://syncpulse-ui-<project number>.europe-west1.run.app/oauth/tiktok/callback`.
- [ ] Time: TikTok reviews the developer registration and the app, usually **several working
      days, sometimes longer**. Start first.

**Part 1: your developer app (at the TikTok API for Business portal,
business-api.tiktok.com/portal).**

1. Log in with your TikTok for Business account and **Become a developer**: fill in your company
   details and submit. Wait for TikTok's approval.
2. Open **My Apps** → **Create** (a new app). Fill:
   - **App name** and **description**: for example "Our SyncPulse Connector: switches our own
     TikTok campaigns on and off when our TV spots air, and reads their daily figures";
   - **Advertiser redirect URL:** your connector's TikTok address, exactly (https, the address
     with the project number, ending in `/oauth/tiktok/callback`);
   - **Scope of permission**, exactly these three and no others (the connector uses nothing
     else; extra permissions can slow the review):
     - **Ads Management → Campaign**: read campaigns and change their status (on / off);
     - **Reporting**: the integrated (consolidated) report, for the daily figures;
     - **Ad Account Management → ad account information**: the account's currency and time
       zone, for the daily figures. Without it switching still works, but no figures are
       collected for that advertiser (the activity log shows the failed pull and why).
3. Submit the app for review and wait for TikTok's approval. Then the app's page shows the
   **App ID** and the **Secret**.

If you change the redirect URL later, the change can take a few minutes to apply: wait about
10 minutes before you try to sign in.

**Part 2: connect it in the connector.**

1. **Auth** → **New auth slot** → Platform **TikTok** → a label → **Create slot**.
2. Paste the **Developer app ID** and the **Developer app secret**. Leave **Access token**
   empty: the sign-in fills it. Click **Save**.
3. Click **Authorise advertisers** → **Continue to TikTok**. Sign in with the TikTok for
   Business login above, select **the advertiser accounts the connector will switch**, and
   confirm.
4. You come back to the connector: **TikTok sign-in complete**. It saves the token and the list
   of advertisers you authorised.
5. Open **Check access**: it lists those advertisers by name; you will pick from them in
   section 8. To add an advertiser later, click **Authorise advertisers** again.

The token doesn't expire, but it stops working if the authorisation is removed in TikTok. Then
click **Authorise advertisers** again.

(If your company already has a long-lived Marketing API token from its own app, you can paste
it into **Access token** instead of signing in.)

---

## 8. Map your campaigns

The **Campaigns** page lists the SyncPulse campaigns Obsidio registered for you. Open one.
For each platform it should drive:

1. Click **Choose … campaigns** on that platform's card.
2. Pick the **auth slot**, then the **account** (one account per platform per campaign). If
   your account isn't in the list, type its ID under **Other account ID**.
3. The table lists that account's campaigns (DV360: insertion orders). For each row choose:
   - **Triggered**: normally **off**, switched **on** while a window is open;
   - **Untriggered**: normally **on**, **paused** while a window is open, back on afterwards;
   - **Not mapped**: left alone (the default).

   Greyed rows can't be mapped, and say why: for example a draft, or a campaign already
   mapped the other way in another SyncPulse campaign. A hint shows when saving would switch a
   row **right now** (for example: a running campaign picked as Triggered is paused at once,
   because "off" is its normal state).
4. Click **Check and preview**. The connector checks every chosen campaign on the platform,
   then lists **every campaign it will touch and what happens to it now**.
5. Click **Confirm and apply**. Nothing is saved or switched before this click.

If the list can't load, open **Paste IDs** and type the IDs instead; they are checked in the
same way. **Refresh lists** reloads the lists from the platform.

**What happens during a window.** When a spot airs, Obsidio sends a window with an end time.
The connector switches the triggered campaigns on, then pauses the untriggered ones (per
platform, only after all of its triggered campaigns are on). At the end time it puts
everything back, on its own: with or without the connection to Obsidio, and after a restart.
A repeat airing makes the window longer; nothing makes it shorter. **Window length is set in
SyncPulse**; the connector only cuts a window that is longer than its local limit
(section 12).

**Changing a mapping during a window.** The preview warns you. Campaigns you add join from
the next window; campaigns you remove go back to their normal state immediately.

---

## 9. Metric sharing (optional)

At the bottom of each campaign's page, **Metric sharing with Obsidio** lets you choose which
daily numbers (impressions, clicks, …) of the mapped ad-platform campaigns Obsidio may
receive, for example to show them next to the TV airings in SyncPulse.

- **Nothing is ticked unless you tick it.**
- The list depends on the platforms you mapped; each metric shows which platforms report it.
  Metrics the connector doesn't collect for a platform aren't offered.
- **Cost** is a separate box. If you tick it, the currency is sent with it.
- *Sharing metrics also shares the IDs and names of the mapped campaigns.*
- **Only what you tick and then confirm is sent.** Saving new ticks opens a
  **Confirm and start sharing** page that lists, per platform, the metrics and the campaigns
  (IDs and names) that will be shared. Nothing new is sent until you press
  **Confirm and start sharing**. Sending starts then, **even while DRY RUN is on** (DRY RUN
  only holds back campaign switching).
- **What is sent:** daily counts (impressions, clicks, video views, engagements, …) and, if
  ticked, cost with its currency, for the days the campaigns were mapped and inside the
  campaign's flight. **No rates** (CTR, view rate, …): Obsidio calculates them from the counts.
  The numbers go to Obsidio after each scheduled pull (every 6 hours) and after
  **Refresh now** on the campaign's report.
- **Un-ticking applies at once and erases.** The connector tells Obsidio to delete every value
  it holds for that metric (all of them if you un-tick everything, including the campaign
  names). If Obsidio can't be reached, the connector keeps trying, also across restarts, until
  the deletion is delivered.
- The campaign page shows whether sharing is on, waiting for your confirmation, or waiting for a
  deletion to be delivered, and the result of the last send. If Obsidio asks you to confirm
  again, the page and the dashboard say so, and nothing more is sent until you do.
- Every change is recorded (who, when, before and after) in the page's **Change history** and
  in the activity log. Each send or deletion is logged as one row (campaign, metric names,
  number of rows, result), never with the values themselves.

Your own reports on the connector work the same whether you share or not.

---

## 10. DRY RUN: check before anything switches

The connector starts in **DRY RUN**. A yellow banner shows on every page. In DRY RUN the
connector reads your platforms and decides exactly what it would do, writes
"DRY RUN: would …" in the activity log, and **switches nothing**.

Use it to check your mapping:

1. Wait for a few windows (the dashboard shows them, with their end time).
2. For each window, check on the dashboard and in the activity log that the right campaigns
   *would* have switched, in the right direction.
3. States marked **simulated** on the dashboard are what a campaign *would* be. Your real
   campaigns are unchanged.

If a campaign is already in the wanted state, the log says "already there, skipped" instead
of "would …". That is normal.

### Going live (together with Obsidio)

Going live is done **together with Obsidio, during the go-live call**, after the DRY RUN
review. Before the call, open **Setup → Go-live checks** in the connector. It shows:

- the current mode and how it changes;
- the feed connection;
- every campaign mapped on every platform it uses;
- no campaign that can't be reached, and no failing restore (`RESTORE_FAILING`);
- at least one window seen per mapping;
- the operating system's age (Google Cloud);
- **Run the platform checks**: signs in to every mapped account with read-only calls and checks
  that each login may *switch* campaigns, not only read them (for Meta: the `ads_management`
  permission, and Manage campaigns for the system user on each mapped ad account; for Google:
  the permission granted at sign-in; TikTok can't tell, so check your app). Nothing is
  changed or stored.

There is no switch in the connector's page, and Obsidio's feed can never change the mode.
During the go-live call you run, in Cloud Shell, from the connector's folder (with `PROJECT`
set as in section 3A):

```
./deploy/gcp/mode.sh --project="$PROJECT" --mode=live
```

It asks you to type the project id and then the word `LIVE`, waits until no window is open,
restarts the connector and checks that it now runs live. The mode is stored on the machine,
so it stays after restarts and updates. The first live window is watched together.

**Going back to DRY RUN** (you can do this yourself at any time):

```
./deploy/gcp/mode.sh --project="$PROJECT" --mode=dry-run
```

You type only the project id. It **always waits until every open window has ended** before it
switches, so each window's restore happens for real (under DRY RUN it would only be
simulated, and that window's campaigns would stay switched). There is no way to force it.

**To stop new windows at once** (an emergency), don't stop the connector. Instead remove the
campaign's mapping on its page (its campaigns go back to normal at once), or ask Obsidio to
revoke your feed key: no new windows arrive, and the open ones still end and restore for real
([docs/TRANSPARENCY.md](docs/TRANSPARENCY.md), section 3).

Each mode change is recorded in the activity log as `dry_run_changed` (from, to, time).

---

## 11. Watch it work

**Dashboard** (refreshes every 5 seconds):

- **Feed**: *Connected*; *Degraded: REST-only, up to 30 s delay* (a firewall blocks the live
  connection, so the connector checks every 30 seconds); *Connecting…* with the last error;
  or *Stopped: action needed*;
- **Alerts** (section 14);
- **Open windows**, with their campaigns, end time and what happened to each campaign;
- **Capture health**: whether Obsidio's TV capture is working, per channel;
- the **catalogue** of your SyncPulse campaigns;
- **Managed entities**: every mapped campaign, its wanted state, its state and the last
  action (with any retry in progress);
- **Storage**: database size and free disk space (an alert shows at 80 % full);
- recent activity.

**Live Monitor**: every window as it opens, is extended and ends.

**Activity log** (**Activity** in the menu): the permanent record of everything: each message
from Obsidio, each call to an ad platform (reads too), each decision, each sign-in and each
change you made. Filter by date, campaign, platform or type. **Mutating calls only** shows
just the calls that changed something on a platform (empty in DRY RUN).

- **Export** downloads the log as CSV or JSONL. **IP addresses and e-mail addresses are
  included unless you tick "Omit IP addresses and emails".**
- **Verify log integrity** checks that no row was changed, removed or inserted since it was
  written: each row is chained to the one before it.
- Nothing in the log is deleted by age.

---

## 12. Settings

- **DRY RUN**: whether it is on, since when, and what that means (section 10). No switch
  here; a link to the go-live checks.
- **Maximum window length**: a safety limit on this machine. **Window length is set in
  SyncPulse**; a window longer than this limit is cut short to it. You can choose **1 to 60
  minutes** (default 60). The page always shows the active value and where it comes from.
  A new limit applies to windows that arrive after you save it; open windows keep their end
  time.
- **Network**: the only hosts the connector may contact (section 15, Egress allowlist),
  and whether the DNS backstop is on.
- **Sign out everywhere**: ends every session in every browser.
- **Change admin password** (this also signs everyone out).

---

## 13. Backups and upgrades

Everything the connector keeps (logins, mapping, windows, activity log, the key that
decrypts the logins) lives on **one data disk** in your project. It survives restarts and
upgrades: you never re-enter anything.

- **Google Cloud:** the install takes a daily snapshot of the data disk at 02:00 (kept 7
  days), and `update.sh` takes one more before every update. To go back to one, in Cloud
  Shell from the connector's folder:

  ```
  ./deploy/gcp/restore.sh --project="$PROJECT"
  ```

  lists the snapshots and changes nothing. Put the name of the one you want between the
  quotes, then:

  ```
  ./deploy/gcp/restore.sh --project="$PROJECT" --snapshot="SNAPSHOT_NAME"
  ```

  It waits until no window is open, stops the connector, takes a **safety snapshot** of the
  current disk (kept, so you can go back), puts a disk made from the chosen snapshot in its
  place (same name, daily snapshots continue), starts the connector and checks it. You type a
  confirmation first. The connector then runs on the data of that day: windows that ended
  since are closed at start-up and their campaigns put back to the baseline.
A snapshot contains your logins together with the key that decrypts them. Protect the
project's disks and snapshots as you protect the logins themselves.

**Upgrading:** `./deploy/gcp/update.sh` (section 3A, "Updating"). **Operating-system
updates:** `./deploy/gcp/update.sh --os-only` about once a month (section 3A).

**After a stop or crash.** Nothing is lost: every decision is saved before the connector acts.
At start-up it puts every mapped campaign back where it should be (in its window state if a
window is still open, otherwise its normal state). This also undoes changes someone made by
hand to mapped campaigns while the connector was down.

---

## 14. Troubleshooting

### Alerts on the dashboard

| Alert | What it means | What to do |
|---|---|---|
| `FEED_UNREACHABLE` | Obsidio hasn't answered for 5 minutes. | Check the machine's internet access, proxy and firewall for `feed.obsidiolabs.com`. Open windows still end on time. |
| `NO_FEED_HEARTBEAT` | No sign of life from Obsidio for 5 minutes. | Usually the same as above. If the connection looks fine, tell your Obsidio contact. |
| *Degraded: REST-only* | A proxy blocks the live connection; windows can start up to 30 s late. | Ask IT to allow WebSockets to `feed.obsidiolabs.com`. |
| Feed stopped, code 4401 / 4403 | Obsidio rejected the feed key, or it was revoked. | Paste a new key in the box on the dashboard. Open windows still end on time. |
| Feed stopped, code 4426 | This connector version is too old. | Install the new version. |
| `KEY_IN_USE` | Another connector uses the same feed key. | Run only one connector per key. |
| `CLOCK_SKEW` | The machine's clock is more than 30 s off. | Fix the time sync (NTP). |
| `RESTORE_FAILING` | A campaign can't be put back after a window (expired login, deleted auth slot, platform error). The connector keeps trying at least every 5 minutes. | Fix the cause shown (often: sign in again on the auth slot). |
| `NO_PERMISSION` | The platform refused a change because the login may not make it (Meta: the campaign exists, but the system user lacks **Manage campaigns** on the ad account, or the token lacks `ads_management`). The connector keeps retrying, so a fix takes effect at the next try. | In Business settings → Users → System users → your system user → Assign assets, give it Manage campaigns on the ad account; check the token's permissions on the slot's **Check access** page. |
| `REPLAY_GAP` | The connector was offline longer than Obsidio keeps history (7 days). Your campaigns are not affected. | Click **Acknowledge**. |
| `DISK_SPACE` | The disk is 80 % full. Nothing is deleted by age. | Free space or make the disk bigger. |
| `HOST_OS_OLD` | The machine's operating system was last updated or checked more than 30 days ago (Google Cloud). | Run `./deploy/gcp/update.sh --project="$PROJECT" --os-only` in Cloud Shell (section 3A). |
| *No longer registered* | Obsidio no longer lists a campaign you mapped. Its open windows still end; no new ones come. | Ask your Obsidio contact if that's unexpected. |

### Messages you may see

| Message or symptom | Likely cause | Fix |
|---|---|---|
| Google Ads: "Your Google Cloud project only has Test access" (Google's codes `CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION`, `ACTION_NOT_PERMITTED` or "developer token not approved") | The Google Cloud project behind your OAuth client only has **Test** access, or the client is in another project. | Apply for **Explorer** on the Google Ads API Overview page of the project that owns the OAuth client (7.1 a). |
| Google Ads: "Google Ads rejected the developer token stored on this slot" | An old developer token is still stored on the slot. | On the slot, tick **Remove the stored value** under Developer token and Save. |
| Google Ads: still an authorisation error after Explorer was approved | A known Google problem with some projects upgraded after 9 September 2026. | Google is rolling out a fix. Its workaround: apply for Explorer in a new Google Cloud project, create the OAuth client there, and sign in again. |
| Google: sign-in worked, but a week later "credentials expired" | The OAuth consent screen is still in **Testing**. | Set it to **In production** (or Internal), then **Sign in with Google** again. |
| Google: "granted the sign-in without this permission" | A permission box was unticked on Google's page. | Sign in again and keep every box ticked. |
| Google: `redirect_uri_mismatch` | The redirect URI in your OAuth client doesn't match. | Copy the exact address from the slot page into the client's authorised redirect URIs. |
| Google: "refused the sign-in code" / sign-in expired | The sign-in took longer than 10 minutes, or the page was reloaded. | Click **Sign in with Google** again. |
| Google Ads: "permission denied" when checking a campaign | The wrong manager account is set (or one is set when you reach the account directly). | On **Check access**, choose the right manager, or **No manager: reach accounts directly**. |
| Meta: no ad accounts listed, although Test connection works | The ad accounts are not assigned to the system user. | Business Settings → System users → **Add assets** (or **Assign assets**), with **Manage campaigns** and **View performance** (7.3 Part 3). |
| Meta: warning "ads_management is missing" | The token was generated without it. | Generate a new token with `ads_management` ticked and paste it. |
| Meta / TikTok: "credentials expired" | The token was revoked (app or access removed). | Generate or authorise again, and paste / save. |
| DV360: no advertisers, or "permission denied" | The Google account is not a DV360 user on that advertiser. | Ask your DV360 admin for a role, then sign in again. |
| "Draft: can't be mapped" | The campaign or insertion order was never activated. | Activate it on the platform first, or pick another. |
| "Not found" when checking a campaign | Wrong account, or the campaign was deleted. | Check the account and the ID. |
| A list doesn't load in the picker | The platform didn't answer, or the login can't list. | **Refresh lists**, or use **Paste IDs**. |
| "Page expired" | The page was open too long, or you were signed out. | Reload the page and try again. |
| "Too many failed attempts" at sign-in | Several wrong passwords. | Wait the time shown; there is no permanent lock-out. |
| Forgot the admin password | It can't be recovered. | Contact Obsidio support. |
| Exit code 4 | The key file that decrypts the logins is missing (for example a partial restore). | Restore the whole data disk from a snapshot (section 13). |
| "connector.db cannot be used" (exit code 5) | The data was written by a newer connector version. | Run that newer version again, or ask Obsidio. |

---

## 15. For your IT contact

- How the connector is built to be safe, what leaves your cloud and how to check it:
  [docs/TRANSPARENCY.md](docs/TRANSPARENCY.md). The feed protocol: [docs/protocol.md](docs/protocol.md).
  Rebuilding from source: [BUILDING.md](BUILDING.md). Reporting a vulnerability:
  [SECURITY.md](SECURITY.md).
- On the VM, a slim, non-root Python container (`python -m agent.main` under `tini`). All
  state is under `/data`, on the data disk: the encrypted store (Fernet; key derived from an
  auto-generated `.keyfile` + `.salt`, no passphrase), `ui_admin.json` (scrypt), `connector.db`
  (SQLite, WAL, `synchronous=FULL`, versioned migrations) and the single-instance lock.
- **Network.** The only listening port is the UI (8181). On Google Cloud, port 8181 is open only to the Cloud Run proxy's subnet
  (and to `35.235.240.0/20` for the IAP TCP fallback); the VM has no external IP.
  Egress is limited to a fixed list: see **Egress allowlist** below.
- **UI security.** Admin password (scrypt) always required, also behind IAP; the IAP e-mail is
  a display and audit label only, never an authorisation input. CSRF tokens on every form,
  Host allowlist, Origin check, strict CSP (no inline script or style), HSTS and `__Host-`
  Secure cookies on an https public URL, login throttling, sessions 2 h idle / 12 h absolute.
  One-time setup token whenever the UI is reachable beyond loopback (`obs_setup_…`, in
  `<store>/setup_token`, deleted on use).
- **Google Cloud settings** (set by the install script): `OBSIDIO_UI_PUBLIC_URL=https://<service>-<project number>.<region>.run.app`,
  `OBSIDIO_UI_TRUSTED_PROXIES=<the proxy's Direct VPC egress subnet>`. Only peers in those
  ranges are trusted for `X-Forwarded-For` and the IAP e-mail header. Everything the script
  creates, the firewall rules and how to read their logs: `deploy/gcp/README.md`.
- **Configuration** is local environment only (`OBSIDIO_FEED_URL`, `OBSIDIO_DRY_RUN`,
  `OBSIDIO_MAX_WINDOW_MINUTES`, `OBSIDIO_STORE_DIR`, `OBSIDIO_UI_*`); the feed can't change any
  of it. Never set `OBSIDIO_FEED_API_KEY` in `.env`: it overrides the key stored by the UI.
- **Health:** `GET /healthz` (unauthenticated) returns 200 unless the restore timer has died
  or `connector.db` is unreadable; the feed state never fails it. It backs the container
  `HEALTHCHECK`.
- **Audit trail:** the activity log in `connector.db` is append-only (triggers) and
  hash-chained. `python -m agent.activity verify --store-dir /data/store` checks it
  (read-only, safe while running). Once a day the connector writes the chain head (last row
  id + hash) to stderr and to the log, so a log collector keeps an independent copy.
- **Wire contract** with the feed: [docs/protocol.md](docs/protocol.md) (v3.1). The connector
  sends the feed a heartbeat (version, uptime, feed lag) and, only for campaigns whose metrics
  were ticked and confirmed (section 9), `POST /v3/metrics`: daily counts and cost (+ currency)
  of the mapped campaigns, with their IDs and names; un-ticking sends a deletion. Each request
  is one activity-log row (`metrics_sent` / `metrics_withdrawn`) without values.

### Egress allowlist

The connector may contact only these hosts, and only over https on port 443. The list is
fixed in the connector's code (`agent/net/egress.py`); no setting adds a platform host. The
only host that comes from configuration is the feed host, taken from `OBSIDIO_FEED_URL`.
Settings → **Network** shows the active list.

<!-- egress-allowlist:start -->
- `feed.obsidiolabs.com`: the Obsidio feed (`wss://…/v3/stream`, falling back to
  `https://…/v3/*`). This is the host of `OBSIDIO_FEED_URL`, the only configurable entry.
- `googleads.googleapis.com`: the Google Ads API (gRPC).
- `oauth2.googleapis.com`: Google sign-in and token refresh (Google Ads, DV360).
- `displayvideo.googleapis.com`: the DV360 API.
- `doubleclickbidmanager.googleapis.com`: DV360 metrics report queries (Bid Manager).
- `storage.googleapis.com`: the DV360 metrics report download (a signed link from Bid
  Manager).
- `graph.facebook.com`: the Meta Graph API.
- `business-api.tiktok.com`: the TikTok API and the TikTok sign-in exchange.
<!-- egress-allowlist:end -->

Only the hosts of the platforms you connect are actually used. Your browser, not the
connector, opens the Google and TikTok sign-in pages.

- **Each client is limited to its own platform.** For example, the Meta client, which
  carries the Meta token, can reach `graph.facebook.com` only. Links taken from a platform's
  answer are checked before they are followed: Meta's next-page links must stay on
  `graph.facebook.com`, and DV360's report link must point at `storage.googleapis.com`.
- **Redirects** are checked hop by hop (the connector doesn't follow redirects anyway).
- **A refused request never leaves the machine.** It fails with the error `egress refused:
  <host> …`, is never retried as a network hiccup, and is written to the activity log as a
  call row with the result `refused` (method, host and path only; never tokens, query strings
  or bodies).
- **Proxies.** `HTTPS_PROXY` / `NO_PROXY` and the system proxy settings are honoured. The
  proxy is the one extra name the connector resolves; the allowlist still applies to every
  request that goes through it.
- **DNS backstop.** As a second check, the connector refuses DNS lookups of any name outside
  the list, your proxy, loopback and the UI address. It is on by default. If it conflicts
  with your proxy set-up, `OBSIDIO_EGRESS_DNS_BACKSTOP=false` turns off **only the
  backstop**; the allowlist itself can't be turned off. The backstop doesn't see the Google
  Ads gRPC channel, which resolves names outside Python; on Google Cloud the network
  firewall policy of the install covers that (below).
- **On Google Cloud, a second layer in the network.** The install puts a firewall policy on
  the connector's network. The machine may open https connections only to:
  - the feed host, `graph.facebook.com` and `business-api.tiktok.com`, each by name;
  - **Google's private API block** (`private.googleapis.com`, `199.36.153.8/30`, Private Google
    Access), for the `*.googleapis.com` hosts above and the install's own image registry. Two
    private DNS zones, visible only to the install's network, point every Google API name and
    `pkg.dev` there. (Google's public API names answer with a different address on each
    lookup, which a firewall rule for a name can't follow reliably; the fixed private block
    can.)

  Every other outbound connection is **denied and logged**. This also covers the Google Ads
  gRPC channel: whatever it looks up, it can only connect where the policy allows. **What this
  layer can't do:** the Google block serves every Google API, so the network can't tell one
  Google API from another. The exact Google host is enforced by the connector itself (the
  allowlist above).
- `OBSIDIO_FEED_URL` must be https. An `http://` feed URL is accepted only for a local test
  feed on loopback (the log then warns at startup); any other `http://` URL is refused, the
  feed client stops with an alert, and open windows still end on time.

### Checking the connector's network traffic yourself

1. **From the activity log.** Every platform call is a row with its method, host and path.
   Export the log as JSONL (section 11), then list the hosts contacted and any refused
   request:

   ```
   jq -r 'select(.http_host) | .http_host' activity.jsonl | sort | uniq -c
   jq -c 'select(.result == "refused")' activity.jsonl
   ```

   Every host in the first list is on the allowlist above. Feed requests have no row with a
   host (the feed host is the one in Settings); refused DNS lookups are `runtime` rows with
   the event `egress_backstop_refused`.
2. **On Google Cloud.** The install's firewall policy logs every allowed and denied
   connection. In Cloud Shell, list the last day's connections (replace `<project>`; the
   policy is `syncpulse-fw` unless you chose another `--prefix`):

   ```
   gcloud logging read 'logName="projects/<project>/logs/compute.googleapis.com%2Ffirewall" AND jsonPayload.rule_details.reference:"firewallPolicy:syncpulse-fw"' --project=<project> --freshness=1d --format='table(timestamp,jsonPayload.disposition,jsonPayload.connection.dest_ip,jsonPayload.connection.dest_port,jsonPayload.rule_details.priority)'
   ```

   Rule 1000 is the feed, Meta and TikTok hosts, 1010 Google's private API block (the Google
   hosts of the allowlist and the image registry), 1200 the secure entrance reaching the
   machine, 2000 everything else. Add
   `AND jsonPayload.disposition="DENIED"` inside the quotes to see only blocked connections:
   expected, none from the connector. The log shows addresses, not names; the rule number
   says which list an address matched.
