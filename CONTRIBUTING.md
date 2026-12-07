# Contributing

Add or update bike-sharing systems in `scrape/systems.py`, then run the test suite before opening a pull request.

## Scheduled jobs

Railway scrapes station data every 10 minutes. The first run of each UTC hour also scrapes weather. `railway.toml` sets the schedule to `1,11,21,31,41,51 * * * *`. `Dockerfile` and `scripts/railway-scrape.sh` define the container and its entry point.

The live scraper workflow in `.github/workflows/scrape.yml` is a manual fallback and must not have a schedule.

GitHub Actions continues to run the monthly archive workflow in `.github/workflows/archive.yml`. It can also be started manually when an archive needs to be rebuilt.
