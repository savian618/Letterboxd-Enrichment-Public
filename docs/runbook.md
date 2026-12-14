# Operations and recovery

## Routine checks

Check **Sync Status** and Actions for failed or partial runs. `python -m film_engine validate` returns only coverage counts and dataset versions. `validate --endpoints` checks public endpoint status codes. A failed public profile page can coexist with a usable RSS feed. When an RSS or TMDB request fails, existing provider data remains available. A partial run exits nonzero after persisting its successful updates.

The weekly workflow checks streaming and metadata every week. Bulk download is due every 28 days by default. Use the full-enrichment dispatch to override that interval. To benchmark offline with downloaded public gzip files, pass `enrich --datasets /path/to/datasets`.

## Manual corrections

Use the Master’s **Manual Overrides** tab. Copy the film key from Film Index. For Film ID matching, put `imdb_id` in Field and `tt…` in Value. Leave Person ID blank. For a narrative role, put `role` in Field, copy the exact Person ID from the Credits view, and enter one of `lead`, `major supporting`, `supporting`, `minor`, or `cameo`. Add a verification date and source note when available. The metadata refresh honors the override. Changes to IMDb IDs may need a manual full-enrichment pass to retrieve credits.

## Backup and rollback

The snapshot ZIP contains one SQLite database and a SHA-256 manifest. SQLite's backup API builds a consistent copy, validates it locally, and atomically renames the packaged snapshot before upload. GitHub updates one private Drive file and uses Drive revisions as rollback points. Runner caches and artifacts do not hold private database state.

To recover the current snapshot, stop any writers and restore into a private local directory.

```sh
python -m film_engine --dry-run restore
python -m film_engine restore
python -m film_engine validate
```

If the latest Drive revision is damaged or contains incorrect updates, download a known good revision from Drive and run `python -m film_engine restore /path/to/previous-snapshot.zip`. After verifying coverage, run `python -m film_engine backup` to promote the recovered database. Keep an occasional independent private snapshot because Drive’s old revision retention is bounded.

If OAuth expires, authorize a new token with the same client and replace the GitHub secret. If a new Drive export is missed, check the folder ID, the file extension and access, and the SHA-256 checkpoints. An unsupported or invalid archive fails its transaction.

Never push the `state/` directory or upload workflow outputs containing private review bodies. Keep the reporting spreadsheet and backup limited to intended viewers.

A 31-day month with five weekly jobs is capped by the configured scheduled-job timeouts at 1,070 standard Linux runner minutes, excluding manual runs and other repositories. At $0.006 per minute this is $6.42 of compute usage. GitHub currently includes $12 per month on Free accounts. Actual execution consumes less if jobs finish before their timeout. Standard private Ubuntu runners advertise 2 CPUs, 8 GB RAM, and 14 GB storage. The hosted job maximum is six hours. [Billing and included compute](https://docs.github.com/en/billing/concepts/product-billing/github-actions) · [Runner specifications](https://docs.github.com/en/actions/reference/runners/github-hosted-runners) · [Actions limits](https://docs.github.com/en/actions/reference/limits)

## December 14 benchmark

The full IMDb pipeline ran twice against 2,338 distinct films from the Unified Master, Enrichment Registry, and live RSS. The final Python 3.12 run on Apple Silicon processed all six datasets in 286.23 seconds with 115,048,448 bytes peak resident memory. The six compressed downloads totaled 1,963,003,068 bytes and took about 28 seconds in the execution environment. Staging requires up to about 795 MB for the largest compressed file, plus the live database, SQLite transaction journal, and packaged backup. The final SQLite database was 41,246,720 bytes and the private Drive snapshot was 9,043,909 bytes. The local dry restore passed and Drive returned the same MD5 and SHA-256 checksums as the uploaded archive.

These are local measurements. Record the first actual hosted run before using these figures to forecast account-level compute consumption. The local baseline used the historical spreadsheets because the account ZIP was unavailable.
