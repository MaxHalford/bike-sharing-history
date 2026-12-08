import utils
from systems import systems


def main():
    with open("README.md", "r") as f:
        readme_contents = f.readlines()

    # Find the start and end indices of the table you want to replace
    table_start = None
    table_end = None
    for i, line in enumerate(readme_contents):
        if line.startswith("| # "):
            table_start = i
        elif table_start is not None and i > table_start and not line.startswith("|"):
            table_end = i - 1
            break

    # Make sure the table was found
    if table_start is None or table_end is None:
        raise RuntimeError("Table not found in README.md")

    # Generate the new table content
    new_table = []
    new_table.append(
        "| # | Country | City | Provider | Branch | Stations | Weather |\n"
    )
    new_table.append(
        "|---|---------|------|----------|--------|----------|---------|\n"
    )
    for i, system in enumerate(
        sorted(systems, key=lambda c: c.country + c.city), start=1
    ):
        city_slug = utils.slugify(system.city)
        provider_slug = utils.slugify(system.provider)
        branch_url = (
            f"https://github.com/MaxHalford/bike-sharing-history/blob/city/{city_slug}"
        )
        branch_tree_url = (
            f"https://github.com/MaxHalford/bike-sharing-history/tree/city/{city_slug}"
        )
        provider = (
            f"{system.provider} *(seasonal)*" if system.seasonal else system.provider
        )
        new_table.append(
            f"| {i:>03} | {system.country} | {system.city} | {provider} | "
            f"[`city/{city_slug}`]({branch_tree_url}) | "
            f"[`{city_slug}/{provider_slug}.geojson`]({branch_url}/data/stations/{city_slug}/{provider_slug}.geojson) | "
            f"[`{city_slug}.json`]({branch_url}/data/weather/{city_slug}.json) |\n"
        )

    # Replace the existing table with the new table
    readme_contents[table_start : table_end + 1] = new_table

    # Write the modified contents back to the README.md file
    with open("README.md", "w") as f:
        f.writelines(readme_contents)


if __name__ == "__main__":
    main()
