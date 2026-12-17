"""``python -m argus.intake sweep|removal|digest|statements``: the scheduled jobs in Azure
(#125, #61, #166). ``python -m argus.intake resweep --from ... --to ...`` takes in the emails of
the lost window again after a database restore (#117)."""

import sys

if sys.argv[1:2] == ["resweep"]:
    from argus.intake.resweep import main as resweep_main

    sys.exit(resweep_main(sys.argv[2:]))

from argus.intake.jobs import main

sys.exit(main())
