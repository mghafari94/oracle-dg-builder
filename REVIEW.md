# DG Builder review — 2026-12-19

## Assessment and architecture

The project has a useful separation between the PySide6 desktop (`gui.py`), typed profile and validation
(`models.py`), SSH execution (`transport.py`, `remote.py`), discovery/pre-flight (`facts.py`, `prechecks.py`),
pure command generation (`rmangen.py`, `methods.py`, `netconf.py`), and orchestration (`workflow.py`).
`job.py` handles detached RMAN jobs; `monitor.py`, `protection.py` and `logical.py` implement specialist
operations. `planner.py` supplies estimates. The new `theme.py` isolates appearance from workflow logic.

Strengths include command previews, explicit host-key approval, separate password input, configuration
backups and managed markers, detached jobs, and typed confirmation for role changes. The GUI remains
a large controller and the database workflows rely heavily on parsing command output. These are reasons
for release-specific lab validation, not grounds for claiming production readiness.

## Changes and rationale

- Replaced the mixed light stylesheet/system palette with complete light and dark Fusion palettes and
  a persisted System/Light/Dark selector. Text, fields, disabled states, selection, combo popups, tables,
  tooltips and status colors are coordinated. Theme updates follow Qt's color-scheme signal.
- Disabled editable fields and all action/preview buttons while work runs. Worker callbacks now execute
  only after QThread finishes, allowing follow-up work without replacing a running thread. Close requests
  cancel local work and defer closing. Cancellation releases unanswered worker confirmation waits.
- Moved widget reads for log masking to the GUI thread; retain the operation's password snapshot and
  mask longer overlapping secrets first. Oracle output and streamed SYS-password echoes are masked at
  the remote-command boundary. Invalid SYS passwords are rejected there too.
- Reject malformed JSON objects, wrong field types, unsupported schema versions, invalid choices and
  out-of-range numbers before widgets can coerce them. Reject trailing newlines in identifier/path
  whitelists and invalid/zero/oversized size literals. Numeric controls now match model limits.
- Save profiles using a temporary file and atomic replacement; failed saves preserve the previous file
  and display an error. Operations obtain fresh database facts instead of reusing another profile's facts.
- Full builds now require a fresh successful pre-flight. Primary preparation verifies role/open mode;
  physical build execution refuses profiles already marked logical. SSH passwords follow their hosts
  after a successful role swap.
- Closed stale/failed SSH connections, bounded channel setup/I/O, closed channels on exceptions, and
  normalized command connection errors for retry handling. Wallet writes restrict existing/new files
  before writing their bytes. Other configuration files retain the previous creation permissions.
- Moved FIFO opening inside the timeout-controlled process. Nonzero job steps without recognized error
  codes no longer become success merely because the list of unexpected Oracle codes is empty.
- Allowed full-length duplicate job names; longer restore-job identifiers get a deterministic hash suffix
  to avoid truncation collisions. Short identifiers stay unchanged. Old long-name restore jobs need
  operator inspection before starting a replacement because their identifiers have changed.
- Nonzero DGMGRL exit status is now a failure even without an ORA/DGM error line. Corrected stale planner
  wording and the README claim that the application never restarts a database.

## Verification

- Windows 11, Python 3.12.16; PySide6 6.12.1, Paramiko 5.1.0, pytest 9.2.0, PyInstaller 6.22.3.
- Final full test collection: **60 passed, 68 skipped, no failures**. Skips are Linux fake-Oracle integration
  tests plus the unavailable Bash syntax checker. WSL was inaccessible in this environment.
- The final collection includes **34 portable regression cases** added by this revision.
- Python compilation passed. PyInstaller produced a Windows application bundle successfully.
- Both themes rendered all six tabs offscreen on Windows. Representative profile, role/protection,
  build and logical tabs were visually inspected with Segoe UI. Main palette text/background combinations
  meet the tests' 4.5:1 contrast threshold. This does not certify every visual state or native dialog.
- No live SSH connection, Oracle server, TDE wallet, database build, switchover, failover or logical
  conversion was performed. Windows system-theme notifications are wired through Qt; actual OS theme
  switching, native title bars, accessibility high-contrast mode, and mixed-DPI displays remain manual checks.
  A simulated Qt scheme notification and persisted manual override were tested.
- `validation/` contains test output and sample screenshots. Dependency versions are recorded in
  `requirements-tested.txt`. The batch script's fresh virtual-environment setup was not separately run.

## Remaining risks and recommended lab checks

1. Server changes span SQL, RMAN and file writes without a transaction/rollback. Configuration writes are
   backed up but remain non-atomic remotely. A failed stage can leave a partly configured database.
2. `NOFILENAMECHECK`, host aliases and shared storage require operator review: different host strings do
   not prove different physical storage. Previews and existing name/path checks cannot establish that.
3. Resume markers identify job steps, not an immutable fingerprint of the entire profile and file list.
   Do not change build method, storage mapping or source between a failure and resume without inspection.
   Concurrent app instances are not coordinated by a robust server lock.
4. Verify mixed-size standby redo logs: the existing aggregation uses maximum size and total count, so
   it can overestimate the number of sufficiently sized logs. Protection checks count logs rather than
   fully validating sizes per redo thread. Broker readiness is not a substitute for inspecting this.
5. Restore/backup modes, source-standby duplication, CDB logical conversion, RMAN recovery tolerances,
   and version-specific broker syntax remain experimental as documented in the original README.
   The abort button targets duplicate jobs only; cancellation is not a server-side rollback.
6. `orapwd` still briefly receives its password in argv. Python strings cannot guarantee secret erasure.
   Failed/cancelled SSH cleanup may leave non-secret temporary scripts. Review server access and logs.
7. Role swap changes the profile's host roles but does not redesign its standby storage layout; review
   storage before using that profile for a new build. MaxProtection is read/applied live in the protection
   tab but remains outside the build profile's two protection choices.

Start with `README.md` run instructions. Use a disposable lab, run pre-flight, inspect each preview,
exercise interruption/re-attachment and failure recovery, then validate the exact Oracle release and
storage topology before operating on production.

Appearance API reference: [Qt QStyleHints](https://doc.qt.io/qtforpython-6/PySide6/QtGui/QStyleHints.html).
