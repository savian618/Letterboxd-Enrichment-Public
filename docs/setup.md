# Setup and deployment

## Configuration

Use Python 3.12 or later and install the project as shown in the README. The repository's `.env.example` is an environment variable reference. Export those values in your shell or supply them through GitHub Secrets and Variables. The application reads `config.yaml` and the process environment.

Download the account export from Letterboxd’s data settings while signed in. Upload the original ZIP to the existing Letterboxd Drive folder or copy it to `exports/`. Export filenames can vary. Keep the newest export’s Drive modification time accurate because automatic reconciliation uses it for ordering.

## Authorize Google

1. In Google Cloud Console, select a project and enable **Google Drive API** and **Google Sheets API**.
2. Open **Google Auth Platform**. For a new single-user project, select **Personal** audience if offered, then create a desktop OAuth client. Use the creator’s account to authorize it. If your existing project uses the External Testing audience, add your account as a test user for initial setup and configure an appropriate production consent audience before relying on unattended operation. External Testing refresh tokens for these scopes expire after seven days. [Google OAuth audiences](https://support.google.com/cloud/answer/15549945)
3. Download the desktop client JSON outside this repository. Run `python scripts/authorize-google.py /absolute/path/client_secret.json /absolute/path/film-engine-token.json`, then complete Google consent in your browser. The script writes the refresh token to a new owner-only file.
4. Set the local environment variable `GOOGLE_OAUTH_JSON` to the contents of that token file. Set `GOOGLE_SHEETS_ID`, `GOOGLE_REGISTRY_ID`, and `GOOGLE_DRIVE_FOLDER_ID` as listed in `.env.example`. Confirm the authorized account can read the registry and folder and edit the reporting spreadsheet.
5. For a Google Workspace shared drive, you can instead share the source items and backup location with a dedicated service account and set `GOOGLE_SERVICE_ACCOUNT_JSON`. Use the smallest suitable shared-drive role. Service accounts have no storage quota for owning files in My Drive. [Google Drive service account storage](https://developers.google.com/workspace/drive/api/guides/handle-errors)
6. Optionally create a TMDB API read token in [TMDB API settings](https://www.themoviedb.org/settings/api). Store it in `TMDB_API_READ_TOKEN`. The collection and IMDb pipeline work without it. For an actor-focused catch-up after adding the secret, run `python -m film_engine enrich --tmdb-only`, then `python -m film_engine publish --actors-only` with your Google authorization. Disable shell history or use a secure prompt to set the local token. For recurring runs, store it in the GitHub Actions secret `TMDB_API_READ_TOKEN`.

OAuth scopes grant Drive read access for finding and downloading newly uploaded archives, Drive per-file write access for the engine-created snapshot, and Sheets access for reporting. Use a Google account with appropriately limited file access if you want narrower effective access. Keep credentials out of logs and git.

## Bootstrap the durable database

```sh
python -m film_engine import --legacy --drive
python -m film_engine sync
python -m film_engine enrich --full
python -m film_engine init-backup
```

If you have already enriched the local collection, run the import of the latest ZIP as needed and bootstrap that database. Copy the returned `drive:FILE_ID` into `DATABASE_BACKUP_LOCATION`. Test access with `python -m film_engine --dry-run restore`. Keep the stable file ID even if you move the backup file. Restrict access to the database backup because it contains your private source records.

## Private GitHub repository

Create a private GitHub repository and push this source tree to its default branch. Check `git status --ignored` and keep `state/`, exports, and credentials local. Under **Settings → Secrets and variables → Actions**, add your Google authorization JSON under the matching **Secret** name and optionally add the TMDB token. Under **Variables**, set `GOOGLE_SHEETS_ID`, `GOOGLE_REGISTRY_ID`, `GOOGLE_DRIVE_FOLDER_ID` and `DATABASE_BACKUP_LOCATION`.

Run **Manual film engine operation → dry-run**, check the restore and public endpoint diagnostics, and then run **incremental-sync**. Confirm the Drive backup changed, the Master received its reporting tabs, and the Sync Status counts agree with the workflow. GitHub Actions supports local schedule time zones. The daily workflow uses 4:17 a.m. Eastern and the weekly workflow uses 4:37 a.m. Eastern on Sundays. [GitHub Actions workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax)

Check your account’s included Actions minutes and existing usage before enabling schedules in production. Set an Actions budget with **Stop usage when budget limit is reached** if you require a hard no-overage policy. The workflows use standard Ubuntu runners and store snapshots in Drive. [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)

## Inputs for the actor audit follow-up

1. In [Letterboxd data settings](https://letterboxd.com/settings/data/), download the complete export ZIP while signed in. Upload the original ZIP to the existing Letterboxd Drive folder, or copy it unchanged into this project’s `exports/` directory.
2. In [TMDB API settings](https://www.themoviedb.org/settings/api), copy **API Read Access Token** into `TMDB_API_READ_TOKEN` for the local process or into the GitHub Actions secret of the same name. Use the read access token rather than the v3 API key. Keep it out of chat, source files, and command output. If you want the agent to run a local refresh, save the token as the only line in a user-readable private file outside the repository, such as `~/.config/film-engine/tmdb-token`, with mode `600`. Share the file path only.
3. For unattended refresh, provide the private GitHub repository and complete the Google OAuth consent steps above. Once configured, dispatch an initial import and then a full enrichment job. The Google and TMDB secrets have separate purposes.
4. For a known credit or role error, provide the film title, year, person, and a cast link or the role tier you want recorded. Use the Manual Overrides tab for a supported title or role correction.

## Public portfolio and private collection

A public repository can contain the application source and synthetic tests. Keep the personal SQLite database, collection archives, Google resource IDs and credentials out of the public repository. The included scheduled workflows are gated to a private deployment repository. The app can also run locally against the same private data. In private deployment variables, set `LETTERBOXD_USERNAME` alongside the Google resource IDs. For local use, copy `config.yaml` to the ignored `config.local.yaml` and set your Letterboxd username there.
