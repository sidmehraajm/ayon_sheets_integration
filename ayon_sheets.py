"""
ayon_sheets.py -- CLI for AYON <-> Google Sheets bidirectional sync.

Commands: setup, push, pull, sync, watch, backfill, reset
"""

from __future__ import annotations
import argparse, logging, os, sys
import yaml
import ayon_connector as ac
import sheets_connector as sc
import sync_engine as se


def setup_logging(level):
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s  %(levelname)-8s  %(name)s -- %(message)s",
        datefmt="%H:%M:%S",
    )


def load_config(path):
    if not os.path.exists(path):
        print(f"[ERROR] Config not found: {path}"); sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def apply_overrides(config, args):
    if getattr(args, "project", None):
        config["ayon"]["project_name"] = args.project
    if getattr(args, "interval", None):
        config["sync"]["watch_interval"] = args.interval
    return config


def bootstrap(config):
    log        = logging.getLogger("bootstrap")
    ayon_cfg   = config["ayon"]
    server_url = os.environ.get("AYON_SERVER_URL", ayon_cfg.get("server_url", ""))
    api_key    = os.environ.get("AYON_API_KEY",    ayon_cfg.get("api_key", ""))
    if not server_url or not api_key:
        print("[ERROR] AYON server URL or API key missing."); sys.exit(1)

    con          = ac.connect(server_url, api_key)
    project_name = ayon_cfg["project_name"]
    schema       = ac.get_project_schema(con, project_name)

    goog_cfg       = config["google"]
    creds_file     = os.environ.get("GOOGLE_CREDENTIALS_FILE",
                                    goog_cfg.get("credentials_file", "credentials.json"))
    spreadsheet_id = os.environ.get("GOOGLE_SPREADSHEET_ID",
                                    goog_cfg.get("spreadsheet_id", ""))

    if not os.path.exists(creds_file):
        print(f"[ERROR] Credentials file not found: {creds_file}"); sys.exit(1)
    if not spreadsheet_id or spreadsheet_id == "YOUR_GOOGLE_SHEET_ID":
        print("[ERROR] spreadsheet_id missing in config.yaml."); sys.exit(1)

    spreadsheet, service = sc.connect(creds_file, spreadsheet_id)
    log.info("Ready -- Project: %s | Sheet: %s", project_name, spreadsheet.title)
    return con, spreadsheet, service, schema


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_setup(args, config):
    print("Running setup...")
    con, spreadsheet, service, schema = bootstrap(config)
    se.setup(con, spreadsheet, service, config, schema)
    print("Setup complete. All tabs created with dropdowns.")


def cmd_push(args, config):
    print("Pushing AYON -> Sheets...")
    con, spreadsheet, service, schema = bootstrap(config)
    summary = se.push(con, spreadsheet, service, config, schema)
    print("Push complete:")
    for ft, count in summary.items():
        print(f"  {ft}: {count} rows")


def cmd_pull(args, config):
    print("Pulling Sheets -> AYON...")
    con, spreadsheet, service, schema = bootstrap(config)
    summary = se.pull(con, spreadsheet, config, schema)
    print("Pull complete:")
    for ft, result in summary.items():
        if isinstance(result, dict):
            print(f"  {ft}: {result['updated']} updated, {result['errors']} errors")


def cmd_sync(args, config):
    print("Running bidirectional sync...")
    con, spreadsheet, service, schema = bootstrap(config)
    result = se.sync(con, spreadsheet, service, config, schema)
    print("Sync complete:")
    print("  Push (AYON->Sheet):")
    for ft, count in result["push"].items():
        print(f"    {ft}: {count} rows")
    print("  Pull (Sheet->AYON):")
    for ft, r in result["pull"].items():
        if isinstance(r, dict):
            print(f"    {ft}: {r['updated']} updated, {r['errors']} errors")


def cmd_watch(args, config):
    interval = getattr(args, "interval", None) or config["sync"].get("watch_interval", 100)
    print(f"Watch mode -- syncing every {interval}s. Ctrl+C to stop.")
    con, spreadsheet, service, schema = bootstrap(config)
    se.watch(con, spreadsheet, service, config, schema, interval=interval)


def cmd_backfill(args, config):
    print("Running snapshot backfill...")
    con, spreadsheet, service, schema = bootstrap(config)
    summary = se.snapshot_backfill(con, spreadsheet, config, schema)
    print("Backfill complete:")
    for ft, count in summary.items():
        print(f"  {ft}: {count} rows populated")


def cmd_reset(args, config):
    print("WARNING: This will delete all folder tabs and recreate them.")
    confirm = input("Type 'yes' to continue: ").strip().lower()
    if confirm != "yes":
        print("Aborted."); return
    con, spreadsheet, service, schema = bootstrap(config)
    se.reset(con, spreadsheet, service, config, schema)
    print("Reset complete. All tabs recreated.")


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="ayon_sheets",
        description="AYON <-> Google Sheets bidirectional sync",
    )
    parser.add_argument("--config",    default="config.yaml")
    parser.add_argument("--project",   help="Override project name")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"])

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup",    help="First-time setup (idempotent)")
    sub.add_parser("push",     help="AYON -> Sheets (one shot)")
    sub.add_parser("pull",     help="Sheets -> AYON (snapshot-based)")
    sub.add_parser("sync",     help="Both directions (pull then push)")
    sub.add_parser("backfill", help="Populate empty snapshot columns")
    sub.add_parser("reset",    help="Delete all tabs and recreate")

    watch_p = sub.add_parser("watch", help="Continuous auto-sync loop")
    watch_p.add_argument("--interval", type=int, default=None)
    return parser


def main():
    parser = build_parser()
    args   = parser.parse_args()
    setup_logging(args.log_level)
    config = load_config(args.config)
    config = apply_overrides(config, args)

    commands = {
        "setup":    cmd_setup,
        "push":     cmd_push,
        "pull":     cmd_pull,
        "sync":     cmd_sync,
        "watch":    cmd_watch,
        "backfill": cmd_backfill,
        "reset":    cmd_reset,
    }
    handler = commands.get(args.command)
    if handler:
        handler(args, config)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
