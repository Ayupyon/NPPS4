"""Print the TOML configuration for an Admin API password."""

import argparse
import getpass
import pathlib
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import npps4.admin_api.auth as auth


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--password", help="Supply a password for non-interactive use")
    args = parser.parse_args()
    password = args.password
    if password is None:
        password = getpass.getpass("Admin password: ")
        if password != getpass.getpass("Confirm admin password: "):
            parser.error("Passwords do not match.")
    if not password:
        parser.error("The admin password cannot be empty.")
    print(f'[admin_api]\nadmin_password_hash = "{auth.hash_password(password)}"')


if __name__ == "__main__":
    main()
