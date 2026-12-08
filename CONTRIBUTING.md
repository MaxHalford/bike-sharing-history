# Contributing

Add or update bike-sharing systems in `scrape/systems.py`, then run the test suite before opening a pull request.

## Scheduled jobs

Railway scrapes station data every 10 minutes. The first run of each UTC hour also scrapes weather. `railway.toml` sets the schedule to `1,11,21,31,41,51 * * * *`. `Dockerfile` and `scripts/railway-scrape.sh` define the container and its entry point.

The live scraper workflow in `.github/workflows/scrape.yml` is a manual fallback and must not have a schedule.

GitHub Actions continues to run the monthly archive workflow in `.github/workflows/archive.yml`. It can also be started manually when an archive needs to be rebuilt.

Run the Archive workflow with `stage_stations` to rebuild every published station month under `stations-v3`. The workflow checks snapshot row counts against the published files. Its final job checks the staged catalog against the full published catalog.

Run with `recover_stations` to retry missing or stale files and verify the full catalog without repeating the city jobs.

After the full staged run passes, set the repository variable `STATION_ARCHIVE_PREFIX` to `stations-v3`. An ordinary Archive run then switches the archive index to that prefix. Existing file URLs retain their original format.
