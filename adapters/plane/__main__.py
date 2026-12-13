"""Preview and initialize one explicitly configured Plane project."""
import argparse
import json
import os
import re
from uuid import UUID

from adapters.http import origin
from adapters.plane import LABEL_VALUES, Plane


def main():
    parser = argparse.ArgumentParser(description="Initialize one configured Plane project")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--client", required=True, choices=LABEL_VALUES["client"])
    args = parser.parse_args()
    try:
        if args.client != os.environ["SIMPLE_PM_CLIENT"]:
            raise ValueError("Client does not match trusted settings")
        endpoint = origin(os.environ["SIMPLE_PM_PLANE_URL"])
        allowed = {origin(value.strip()) for value in os.environ["SIMPLE_PM_PLANE_ALLOWED_ORIGINS"].split(",")}
        if endpoint not in allowed:
            raise ValueError("Plane origin is not approved")
        project = UUID(os.environ["SIMPLE_PM_PLANE_PROJECT"])
        workspace = os.environ["SIMPLE_PM_PLANE_WORKSPACE"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", workspace):
            raise ValueError("Invalid workspace slug")
        plane = Plane(endpoint, workspace, project, os.environ["SIMPLE_PM_PLANE_TOKEN"])
        print(json.dumps(plane.initialize(args.apply), ensure_ascii=False))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"Plane initialization failed ({type(error).__name__})\n")


if __name__ == "__main__":
    main()
