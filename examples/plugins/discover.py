"""List installed plugin factories without importing their modules."""

import json
from importlib.metadata import distributions

import agents


def main() -> None:
    api = getattr(agents, "PLUGIN_API_VERSION", None)
    if api is None:
        raise SystemExit("This SDK has no plugin API. Install the SDK wheel from this branch.")

    rows = []
    for package in distributions():
        for entry in package.entry_points:
            if entry.group.startswith("openai_agents.plugins.v"):
                rows.append(
                    {
                        "plugin": entry.name,
                        "distribution": package.metadata["Name"],
                        "version": package.version,
                        "factory": entry.value,
                        "group": entry.group,
                        "api_matches": entry.group == f"openai_agents.plugins.v{api}",
                        "requires": package.requires or [],
                    }
                )
    rows.sort(key=lambda row: (str(row["plugin"]), str(row["distribution"])))
    print(json.dumps({"installed_api": api, "packages": rows}, indent=2))


if __name__ == "__main__":
    main()
