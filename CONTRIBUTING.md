# Contributing

Add or update bike-sharing systems in `scrape/systems.py`, then run the test suite before opening a pull request.

## Scheduled jobs

Railway scrapes active station data every 10 minutes. Only explicitly seasonal feeds that continuously return HTTP 404 or HTTP 410 for at least 12 hours, with at least six observations, are paused. A valid empty feed qualifies only for a system explicitly configured with documented seasonal empty-feed behavior. A gap longer than one hour or any other outcome resets the unavailability window. Other empty feeds, malformed responses, rate limits, authentication errors, server errors, timeouts, DNS, TLS, and connection failures remain visible errors at the normal cadence. Paused feeds are probed once every six hours and return to the normal cadence automatically after a non-empty response. The lifecycle state is stored in each city branch's station scrape metadata, so it survives deployments without a separate database. The first run of each UTC hour also scrapes weather. `railway.toml` sets the schedule to `1,11,21,31,41,51 * * * *`. `Dockerfile` and `scripts/railway-scrape.sh` define the container and its entry point.

The live scraper workflow in `.github/workflows/scrape.yml` is a manual fallback and must not have a schedule.

GitHub Actions continues to run the monthly archive workflow in `.github/workflows/archive.yml`. It can also be started manually when an archive needs to be rebuilt.

Run the Archive workflow with `stage_stations` to rebuild every published station month under `stations-v3`. The workflow checks snapshot row counts against the published files. Its final job checks the staged catalog against the full published catalog.

Run with `recover_stations` to retry missing or stale files and verify the full catalog without repeating the city jobs.

After the full staged run passes, set the repository variable `STATION_ARCHIVE_PREFIX` to `stations-v3`. An ordinary Archive run then switches the archive index to that prefix. Existing file URLs retain their original format.
