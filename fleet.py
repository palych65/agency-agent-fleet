#!/usr/bin/env python3
"""Agency Agent Fleet: command line.

  python fleet.py demo                     the whole loop offline: no keys, nothing sent
  python fleet.py run                      start the bot (webhook + Gmail + Telegram loops)
  python fleet.py check                    what is configured and what is missing
  python fleet.py preset list              the agency presets that ship with the fleet
  python fleet.py preset check <id>        validate a preset (yours or a shipped one)
  python fleet.py preset feeds <id>        fetch each news feed of a preset once
  python fleet.py digest [--no-post]       build today's industry digest
  python fleet.py tracker                  the client tracker, as text
  python fleet.py invoice <client> <service-id> [qty] [--deposit]
  python fleet.py brief <client>           write the onboarding document for a client
"""
from __future__ import annotations

import argparse
import sys


def cmd_preset(args) -> int:
    from fleet import preset
    if args.action == "list":
        for pid in preset.available():
            p = preset.load(pid)
            print(f"{pid:28} {p.name}: {p.data.get('summary', '')[:90]}")
        return 0
    if not args.id:
        print("give a preset id (python fleet.py preset list)")
        return 2
    if args.action == "check":
        problems = preset.validate(args.id)
        for line in problems:
            print(f"  - {line}")
        print(f"{args.id}: {'ok' if not problems else f'{len(problems)} problem(s)'}")
        return 1 if problems else 0
    if args.action == "feeds":
        from fleet import digest
        bad = 0
        for feed in preset.load(args.id).section("news").get("feeds") or []:
            items = digest.fetch_feed(feed["url"])
            bad += not items
            print(f"  {'ok ' if items else 'BAD'} {len(items):3} items  {feed['name']}  {feed['url']}")
        return 1 if bad else 0
    return 2


def cmd_demo(args) -> int:
    from fleet import demo
    return demo.main(preset_id=args.preset, keep=args.keep)


def cmd_run(args) -> int:
    from fleet import app
    return app.main()


def cmd_check(args) -> int:
    from fleet import app
    return app.check()


def cmd_digest(args) -> int:
    from fleet import digest
    result = digest.run(post=not args.no_post)
    for pick in result["picks"]:
        print(f"- {pick['title']} ({pick['source']})\n  {pick['why']}\n  {pick['link']}")
    print(f"{len(result['picks'])} pick(s) for {result['date']}")
    return 0


def cmd_tracker(args) -> int:
    from fleet import tracker
    print(tracker.board())
    return 0


def cmd_invoice(args) -> int:
    from fleet import invoices, store
    client = store.client_find(args.client)
    if not client:
        print(f"no client matches '{args.client}'")
        return 1
    inv = invoices.create(client["id"], [{"service": args.service, "qty": args.qty}], deposit=args.deposit)
    print(f"{inv['number']}: {inv['total']:.2f} -> {inv['path']} (card posted for approval)")
    return 0


def cmd_brief(args) -> int:
    from fleet import briefs, store
    client = store.client_find(args.client)
    if not client:
        print(f"no client matches '{args.client}'")
        return 1
    doc = briefs.build(client["id"])
    print(f"{doc['document']} written: {doc['path']} (card posted for approval)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command")

    p = sub.add_parser("demo")
    p.add_argument("--preset", default="")
    p.add_argument("--keep", action="store_true", help="keep the demo's data folder and print where it is")
    p.set_defaults(fn=cmd_demo)

    sub.add_parser("run").set_defaults(fn=cmd_run)
    sub.add_parser("check").set_defaults(fn=cmd_check)

    p = sub.add_parser("preset")
    p.add_argument("action", choices=("list", "check", "feeds"))
    p.add_argument("id", nargs="?", default="")
    p.set_defaults(fn=cmd_preset)

    p = sub.add_parser("digest")
    p.add_argument("--no-post", action="store_true")
    p.set_defaults(fn=cmd_digest)

    sub.add_parser("tracker").set_defaults(fn=cmd_tracker)

    p = sub.add_parser("invoice")
    p.add_argument("client")
    p.add_argument("service")
    p.add_argument("qty", nargs="?", type=float, default=1)
    p.add_argument("--deposit", action="store_true")
    p.set_defaults(fn=cmd_invoice)

    p = sub.add_parser("brief")
    p.add_argument("client")
    p.set_defaults(fn=cmd_brief)

    args = ap.parse_args(argv)
    if not getattr(args, "fn", None):
        ap.print_help()
        return 2
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
