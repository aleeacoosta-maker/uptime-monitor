"""Allow ``python -m uptime_monitor``."""

import sys

from uptime_monitor.cli import main

sys.exit(main())
