#!/usr/bin/env python3
import argparse
import os

import database

def main():
    parser = argparse.ArgumentParser(description="Secure Admin Management for Delta Chat Username Bot")
    parser.add_argument("--email", help="Set the administrator's email address")
    parser.add_argument("--fingerprint", help="Set the administrator's cryptographic fingerprint")
    parser.add_argument("--reset", action="store_true", help="Clear admin credentials and turn /initadmin off")

    args = parser.parse_args()

    if not any([args.email, args.fingerprint, args.reset]):
        parser.print_help()
        return

    database.init_db()

    if args.reset:
        database.set_config("admin_dc_email", "")
        database.set_admin_fingerprint("")
        # a cleared admin is not the same as a fresh install: /initadmin stays off
        database.set_config("admin_bootstrap_closed", "1")
        print("✅ Admin credentials have been completely cleared.")
        print("   /initadmin stays off until you set a new admin here (--fingerprint or --email).")
        if os.getenv("ADMIN_DC_FINGERPRINT") or os.getenv("ADMIN_DC_EMAIL"):
            print("⚠️ ADMIN_DC_FINGERPRINT / ADMIN_DC_EMAIL is set in the environment and still applies.")

    if args.email:
        database.set_config("admin_dc_email", args.email)
        database.set_config("admin_bootstrap_closed", "")
        print(f"✅ Admin email set to: {args.email}")

    if args.fingerprint:
        fp = args.fingerprint.strip().upper()
        database.set_admin_fingerprint(fp)
        database.set_config("admin_bootstrap_closed", "")
        print(f"✅ Admin fingerprint set to: {fp}")

if __name__ == "__main__":
    main()
