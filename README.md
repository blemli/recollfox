# recollfox

Export Firefox browsing history for [Recoll](https://www.recoll.org/) to index.

<img src="recollfox.svg" style="zoom:25%;" />



A cron job runs every minute, exporting new history entries into Recoll's web queue format. Recoll indexes them on its next run.

## Install

```bash
curl -sL blem.li/recollfox | sh
```

This downloads the export script, enables Recoll's web queue indexing, sets up a cron job (every minute), and backfills the last 90 days of your history. To go back further on a first install (`0` = everything):

```bash
curl -sL blem.li/recollfox | RECOLLFOX_DAYS=365 sh
```

On an existing install, change `--days` in `crontab -e` and delete `~/.local/share/recollfox/last_visit_date` to export again from the start.

## Options

```
recollfox.py [--days N] [--verbose]
```

- `--days N` — skip history older than N days (`0` = no limit; default `$RECOLLFOX_DAYS` or `0`)
- `--verbose` — print a summary of each run. Without it the script is silent unless something fails, so cron doesn't send mail
- `RECOLLFOX_FETCH_MAX=N` (environment, e.g. in front of the command in `crontab -e`) — pages fetched per run, default 20; `0` never fetches and exports title and description only

## How it works

- Reads Firefox's `places.sqlite` (read-only, safe while Firefox is running)
- Exports each visited URL as a pair of files in `~/.recollweb/ToIndex/`:
  - `_<hash>` — metadata (URL, title, type)
  - `<hash>` — the page's HTML as fetched; Recoll extracts the text and shows the page in previews
    - A Content-Security-Policy tag in front keeps the copy inert: opened in a browser it runs no scripts and makes no requests
- Fetches each page itself (plain HTTP, no JavaScript), so content is not identical to what Firefox shows
  - At most 20 pages per run, 20 s and 512 KB per page
  - Skips localhost and private/internal addresses; failed fetches fall back to a stub with title and description
  - Does nothing while the machine is offline
- Tracks the last exported timestamp to only process new entries; a run that hits the fetch cap resumes on the next run
- Recoll picks up the queue files on its next indexing run
- Recoll keeps web pages in a size-limited cache; raise `webcachemaxmbs` in `~/.recoll/recoll.conf` if older pages drop out of the index

## Uninstall

```bash
crontab -l | grep -v recollfox | crontab -
rm -rf ~/.local/share/recollfox
```
