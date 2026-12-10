"""Write many messages into one mailbox. Used by the two-process tests.

Usage: write_many.py MAILBOX SENDER RECIPIENT COUNT [--limits]

Without --limits the send cap and size limit are switched off: the run
then tests id assignment under two writers, not the limits. With
--limits it prints one line per message: "sent ID" or "refused REASON".
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import collab  # noqa: E402


def main():
    path, sender, recipient, count = sys.argv[1:5]
    limits = "--limits" in sys.argv[5:]
    if not limits:
        collab.Mailbox.check_limits = lambda self, sender, extra=0: None
    with collab.Mailbox.open(path) as mailbox:
        for number in range(int(count)):
            try:
                sent = mailbox.write_message(sender, recipient, "inform", f"{sender} {number}\n")
            except collab.CollabError as err:
                if not limits:
                    raise
                print(f"refused {err}", flush=True)
                continue
            if limits:
                print(f"sent {sent}", flush=True)


if __name__ == "__main__":
    main()
