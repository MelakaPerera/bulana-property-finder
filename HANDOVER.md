# Handing Bulana Property Finder to the agent

After the handover:

- **ikman.lk** is still scraped by GitHub every day at 5 am. Nothing changes.
- **LankaPropertyWeb** is collected by *Bulana Collector* on the agent's Windows
  computer, which uploads to this GitHub project with a limited key.
- **Your Mac's** 7 am job switches itself off automatically the first time it
  sees an upload from the agent's computer.
- The project, website address and GitHub account stay yours.

## 1. Create a key for the agent's computer (5 minutes)

The key lets the collector upload to this one project and nothing else.

1. On github.com, click your picture (top right) → **Settings** →
   **Developer settings** (bottom of the left menu) → **Personal access tokens**
   → **Fine-grained tokens** → **Generate new token**.
2. Fill in:
   - **Token name:** `Bulana Collector - agent's PC`
   - **Expiration:** the longest offered (choose *Custom* and pick a date a year
     ahead if *No expiration* is not offered)
   - **Repository access:** *Only select repositories* →
     `bulana-property-finder`
   - **Permissions → Repository permissions → Contents:** *Read and write*
     (leave everything else as it is)
3. Click **Generate token** and copy it. It starts with `github_pat_` and is
   shown only once.

## 2. Send the agent three things

| What | Value |
| --- | --- |
| The website | https://melakaperera.github.io/bulana-property-finder/ |
| The install guide | https://melakaperera.github.io/bulana-property-finder/install.html |
| The key | send it privately, for example in a WhatsApp message, never in a public place |

The guide walks them through downloading `BulanaCollector.exe`, getting past
the Windows SmartScreen warning, pasting the key and clicking Install.

## 3. Check it worked

About 20 minutes after they install:

- **GitHub → Actions → Daily property update**: a run started by
  `repository_dispatch` should appear and succeed. Its *Fetch uploaded
  LankaPropertyWeb listings* step shows `... (Windows collector)`.
- The next morning, your Mac's log (`~/Library/Logs/bulana-lpw-upload.log`)
  ends with "Switching this Mac's schedule off".

## Later

- **Key expiry:** set a reminder a week before the key's expiry date. Create a
  new key the same way and send it; the agent opens *Bulana Collector* from the
  Start menu → **Change key**.
- **Fixing the collector** (for example after LankaPropertyWeb changes its
  layout): change the code, commit, then push a new version tag such as
  `git tag collector-v1.0.1 && git push origin collector-v1.0.1`. GitHub builds
  and publishes it, and the agent's copy updates itself on its next run.
- **Changing districts or town aliases:** edit `config.json` and push. The
  collector downloads the latest settings each run, no new version needed.
- **If the agent's computer stops uploading**, the site keeps the last
  LankaPropertyWeb listings for 14 days, then drops them. To take the job back
  temporarily, run `scripts/mac-lpw-upload.sh` on your Mac.
