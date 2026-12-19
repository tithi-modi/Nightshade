"""
Nightshade Seed Engine - doomsday.py
Pulls the DOOMSDAY lever for the running bot (main.py).

What happens: within about a second, the bot closes ALL of its open positions
at market (Bifrost positions too, even at a loss) and exits. The DOOMSDAY file
stays in place afterwards, so the bot will refuse to restart until you clear it.

Does not need MetaTrader5. Run it with normal Python from the bot's folder:

    python3 doomsday.py            # pull the lever
    python3 doomsday.py --clear    # remove the lever so the bot can start again

(Equivalent by hand:  touch DOOMSDAY   /   rm DOOMSDAY)
"""

import datetime
import os
import sys

DOOMSDAY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "DOOMSDAY")


def main() -> int:
    if "--clear" in sys.argv:
        if os.path.exists(DOOMSDAY_FILE):
            os.remove(DOOMSDAY_FILE)
            print("DOOMSDAY file removed. The bot can be started again.")
        else:
            print("No DOOMSDAY file present. Nothing to clear.")
        return 0

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    with open(DOOMSDAY_FILE, "w") as f:
        f.write(f"DOOMSDAY requested {stamp}\n")
    print(f"DOOMSDAY pulled at {stamp}.")
    print("The bot will close ALL positions and exit within a few seconds.")
    print("Watch the bot's terminal / logs/nightshade.log for 'DOOMSDAY COMPLETE'.")
    print("To start the bot again later:  python3 doomsday.py --clear")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())