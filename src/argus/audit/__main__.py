"""``python -m argus.audit``: the nightly copy of the audit log and its check (#83).

``python -m argus.audit restore-events ...`` brings audit events back from the nightly copies
after a database restore (#116, :mod:`argus.audit.restore`).
"""

import sys

if sys.argv[1:2] == ["restore-events"]:
    from argus.audit.restore import main as restore_main

    sys.exit(restore_main(sys.argv[2:]))

from argus.audit.nightly import main

sys.exit(main())
