"""Write many messages into one mailbox. Used by the two-writer test.

Usage: write_many.py MAILBOX SENDER RECIPIENT COUNT

The send cap and size limit are switched off here: this script tests id
assignment under two writers, not the limits.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import collab  # noqa: E402


def main():
    path, sender, recipient, count = sys.argv[1:5]
    collab.Mailbox.check_limits = lambda self, sender, extra=0: None
    with collab.Mailbox.open(path) as mailbox:
        for number in range(int(count)):
            mailbox.write_message(sender, recipient, "inform", f"{sender} {number}\n")


if __name__ == "__main__":
    main()
