"""Print the agent's numbers and conversations of the last hours (for the report in Claude).

Reads AGENT_URL and ADMIN_TOKEN from the local .env file (never committed). The token is
only sent to your own server and is never printed.
Usage: python scripts/agent_report.py [hours]   (default 12)
"""
import pathlib
import sys
import urllib.error
import urllib.request

ENV = pathlib.Path(__file__).resolve().parent.parent / ".env"


def read_env() -> dict[str, str]:
    values = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"')
    return values


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    env = read_env()
    url, token = env.get("AGENT_URL", "").rstrip("/"), env.get("ADMIN_TOKEN", "")
    if not (url and token):
        print("SETUP MISSING: put AGENT_URL and ADMIN_TOKEN in the .env file of the project.")
        return 1
    hours = sys.argv[1] if len(sys.argv) > 1 else "12"
    req = urllib.request.Request(f"{url}/admin/report?hours={hours}", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            print(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print("REFUSED: the admin word in .env does not match Render." if e.code == 401 else f"SERVER ERROR {e.code}")
        return 1
    except OSError as e:
        print(f"SERVER NOT REACHABLE: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
