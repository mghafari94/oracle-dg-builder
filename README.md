# DG Builder

Windows desktop application (PySide6) that builds an Oracle Data Guard physical standby for
Enterprise Edition with `RMAN DUPLICATE ... FOR STANDBY FROM ACTIVE DATABASE` and the Data Guard broker.

The application runs on Windows and drives the Linux database servers over SSH (paramiko).
No Oracle client is needed on the PC.

## Screenshots

Windows 11, light theme, native controls.

![Home](docs/screenshots/01-home.png)

| | |
|---|---|
| ![Profile and Quick start](docs/screenshots/02-profile.png) **Profile**: two server addresses and a login; **Detect everything** fills the rest | ![Build standby](docs/screenshots/04-build-standby.png) **Build standby**: eight stages, each with Preview and Run |
| ![Pre-flight](docs/screenshots/03-preflight.png) **Pre-flight**: read-only checks before anything is built | ![Monitor](docs/screenshots/05-monitor.png) **Monitor**: broker state, lag and apply rate |
| ![Role and protection](docs/screenshots/06-role-protection.png) **Role / protection**: switchover, failover, reinstate, protection mode | ![Logical standby](docs/screenshots/07-logical-standby.png) **Logical standby**: one-way conversion with readiness checks |

## Requirements

Check this list before the first run. Pre-flight verifies most of the server items and reports what is missing, but it
cannot fix them.

### On the Windows PC

- Windows 10 or 11 (the supported platform; the newest look is on Windows 11).
- Python 3.10 or later with `pip install -r requirements.txt` (PySide6 6.6+, paramiko 3.4+), or the `DGBuilder.exe`
  built by `build_windows.bat`.
- No Oracle client, no `sqlplus`, no `rman` on the PC. Everything runs on the servers over SSH.

### Network and accounts

- The PC reaches both servers on SSH (TCP 22).
- The two servers reach each other on the listener port (1521 unless the listener uses another port; Detect reads the
  real port). Open it in `firewalld` or any other firewall on both servers.
- Each server can resolve the other one by the name or address you put in the profile. Without DNS, add both to
  `/etc/hosts` on both servers.
- An SSH login that is `root`, the Oracle software owner, or any user that can run `sudo -n -u <oracle owner>` without a
  password and without `requiretty`. Detect uses read-only commands only.
- The SYS password of the primary database. It is typed in the top bar, sent over stdin and never written to disk.
- Clocks on both servers within a few seconds (Pre-flight warns above 5 s).

### Primary server

- Oracle Database Enterprise Edition, release 11.2 to 26ai, single instance (a RAC primary is blocked unless
  "Allow RAC primary" is ticked).
- Database open in ARCHIVELOG mode, started with an spfile, with a password file.
- A listener process running. DG Builder adds the static entry and reloads it.
- Enough free space for archived logs and the standby redo logs that the build adds.

### Standby server

- The same operating system family, the same Oracle release and the same patch level as the primary.
- Oracle Database **software only** installed (`ORACLE_HOME` exists, no database created), by the same OS owner and
  groups as on the primary. DG Builder does not install Oracle software.
- A listener. Build stage 2 creates `listener.ora` when the home has none and starts a stopped listener. A listener
  that belongs to Grid Infrastructure is not started by DG Builder: use `srvctl start listener`.
- Free disk space for the whole database plus the recovery area. Pre-flight compares the file sizes with the free space.
- If the primary uses ASM disk groups for the standby files, Grid Infrastructure must be running on the standby and the
  disk groups must already exist. Set `GRID_HOME` in the profile so that Pre-flight can read them with `asmcmd`.
- No instance of the same name already running. Stage 3 refuses a database that is mounted or open.

### Optional

- **Active Data Guard** licence, only for stage 8 (open the standby read only).
- **TDE**: FILE keystores with a non-local AUTO_LOGIN wallet are copied automatically. Other wallet types need TDE mode
  `manual`.
- **Flashback Database** on the old primary if you want to use **Reinstate** after a failover.

### Tested environments

- Automated tests run the whole build against fake Oracle tools that simulate 11.2, 12.1, 12.2, 18c, 19c, 21c and 26ai.
  They check syntax and logic, not a real database.
- Lab runs on real servers (virtual machines): Oracle Database Enterprise Edition 26ai, with file system storage and with ASM
  (the first lab ran 23.26.4 on two Oracle Linux machines without ASM).
  Other releases and other platforms are supported by design but have not been run in a lab yet.

## Reviewed revision (2026-12-19)

See [REVIEW.md](REVIEW.md) for the architecture review, fixes, validation evidence and remaining risks.
Choose **System**, **Light**, or **Dark** in the top-right appearance selector. System follows Qt's Windows
appearance notification; the choice is remembered independently of database profiles. Both fixed themes
set the complete palette, including text, disabled controls, popups and tables.

Python **3.10+** is required. Start from the extracted `dg_builder` directory:

```bat
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m dgb
```

For reproducible dependencies from this review, use `requirements-tested.txt` instead (includes test/build tools).
`Run stages 1-7` now runs fresh pre-flight checks and stops on FAIL before making build changes.
For resuming an existing build, preview and run the relevant individual stage; a running standby can
legitimately block a new full-build pre-flight. Individual stages retain their own targeted checks.
Closing during work requests local cancellation and leaves the window open until the worker finishes;
close again afterwards. Detached server jobs continue. **Abort build job** stops
the detached RMAN job of the current build method on the server.

## Run

    pip install -r requirements.txt
    python -m dgb

Or build an exe with `build_windows.bat` (PyInstaller; the entry script is `run_dgbuilder.py`, not `dgb\__main__.py`, because that file uses a relative import).

## Workflow

1. **Profile** - primary and standby hosts, ORACLE_HOME / SID / DB_UNIQUE_NAME, storage layout
   (`omf` = db_create_file_dest, `convert` = explicit convert pairs), duplicate and Data Guard options.
   Passwords are typed in the top bar and are never saved in the profile.
2. **Pre-flight** - read-only checks (edition, ARCHIVELOG, spfile, password file, RAC, TDE, versions,
   patches, clock skew, RAM, free space, SYS login through the listener, SRL plan) and suggestions
   (channels, SECTION SIZE, recovery area size).
3. **Build standby** - seven idempotent stages: prepare primary, network, prepare standby,
   RMAN duplicate, post-duplicate, broker, verify. Every stage has Preview (shows the exact commands).
   Optional stage 8 opens the standby read only (Active Data Guard licence required).
4. **Monitor** - broker status, transport and apply lag.
5. **Role / protection** - validate, switchover, failover, reinstate (typed confirmation), and
   **protection mode change** (see below).
6. **Logical standby** - convert the physical standby into a logical standby (see below).

## Protection mode change

Tab 5 reads the current mode, shows the exact DGMGRL plan (Preview) and applies it after you type the new mode.
Rules used (Oracle Data Guard broker documentation):

- MaxPerformance cannot go straight to MaxProtection; the plan goes through MaxAvailability.
- MaxAvailability needs LogXptMode SYNC or FASTSYNC (FASTSYNC from 12.1) and standby redo logs.
- MaxProtection needs SYNC and standby redo logs, and waits for a synchronized standby
  (`V$ARCHIVE_DEST_STATUS.SYNCHRONIZATION_STATUS = OK`) before it is set. The primary shuts down if it cannot write
  redo to a synchronized standby; with only one standby, a standby outage stops the primary.
- No restart is needed. Lowering the mode sets the mode first and LogXptMode ASYNC afterwards.
- The build stage 6 never changes a mode that is already set, so re-running it cannot downgrade the configuration.

## Logical standby

Tab 6 converts the physical standby built by this tool into a logical standby (SQL Apply):

1. Detach and stop Redo Apply: `REMOVE DATABASE ... PRESERVE DESTINATIONS` in the broker (the redo transport
   destination stays), `dg_broker_start=FALSE` and `RECOVER MANAGED STANDBY DATABASE CANCEL` on the standby.
2. `DBMS_LOGSTDBY.BUILD` on the primary and two log switches.
3. `ALTER DATABASE RECOVER TO LOGICAL STANDBY <new name>`, then `SHUTDOWN IMMEDIATE` and `STARTUP MOUNT`
   (typed confirmation). DB_NAME and DBID change.
4. `ALTER DATABASE OPEN RESETLOGS` and `START LOGICAL STANDBY APPLY IMMEDIATE`, then a poll of the SQL Apply state.

Readiness checks cover: primary protection mode (must be MaxPerformance), role and ARCHIVELOG, unsupported tables
(`DBA_LOGSTDBY_UNSUPPORTED`), tables without a unique row identifier, CDB warning, standby spfile and recovery area,
explicit local archive destinations, broker membership and the SYS password.

The conversion is one-way. The broker is not used for the logical standby, so switchover, failover and the protection
mode tab refuse to run once the profile says the standby is logical. Switchover for a logical standby, SQL Apply
tuning (`DBMS_LOGSTDBY.APPLY_SET`, `SKIP`) and RAC standbys are not automated. Take a full backup of the logical standby
after SQL Apply has started (backups of the primary cannot restore it). The tool relies on the recovery area for
archived logs of every kind; without one on both sides it stops and asks you to configure `LOG_ARCHIVE_DEST_n` by hand.

## Large databases, lost connections and closed applications

Honest summary: no tool can guarantee that a build of 100+ TB succeeds. What this application does:

- **The RMAN duplicate runs detached on the server** (`setsid nohup`), as job `dup_<standby_unique_name>` in
  `$HOME/dgb_jobs/` of the OS user that runs RMAN (override with the variable `DGB_JOB_BASE`). A dropped SSH
  connection, a sleeping PC or a closed application does **not** stop RMAN. The application only polls the job.
- **Polling reconnects by itself** (back-off, up to about 2 hours of consecutive failures). The job is not affected.
- **Progress:** a bar on every page (and the window title) shows percent, copied size and the estimated time left. The
  numbers come from the RMAN rows in `V$SESSION_LONGOPS` and the datafile sizes, so they are estimates; 100% appears only
  when RMAN has finished. While the copy is done and archived redo is applied, the bar stays at 99%.
- **Closing the application:** the copy goes on. The next start shows a reminder with the job, server and start time.
  Enter the passwords (they are never saved) and press **Reconnect and continue**: DG Builder follows the same job and then
  runs stages 5 to 7. It never starts a second copy. These last stages wait until the application is open again.
- **Re-attach by hand:** running stage 4 again does the same for the copy. If the job has finished, it reports the result.
- **Cancel** in the application does not stop the job. Use **Abort build job** to stop it on the server.
- **The SYS password** is handed to the job through a private fifo (mode 600). It is read once into a shell variable
  that is not exported, and it is never in a file, in argv or in the environment. `run.sh` contains no secret.
- **Not resumable:** an active duplicate that fails cannot be continued. The application tells you so, shows the RMAN
  errors, and a new attempt needs 'Prepare standby' again after you clean up the leftovers. This is an RMAN property.
  The restartable alternative is `RESTORE DATABASE FROM SERVICE` (12.1+, with `SECTION SIZE`), followed by
  `RECOVER DATABASE FROM SERVICE`. It is implemented as the `restore_service` build method (see "Build methods" below); it was tested only against fake tools.
- **systemd:** if the server has `KillUserProcesses=yes` in `logind.conf`, processes of a logged-out user can still be
  killed even with `setsid`. Use `loginctl enable-linger <oracle user>` or set the option to `no`. If the process
  vanishes without an exit code the application reports it as "disappeared".
- **Planner:** enter the expected throughput (MB/s) in the profile. Pre-flight then shows an estimated copy time, the
  amount of redo generated during the copy, and warns when it is large compared with the primary recovery area
  (archived logs the standby still needs must not be deleted). The numbers are estimates only.

## Build methods (stage 4)

Profile field `build_method`:

| value | releases | what it does |
|---|---|---|
| `duplicate` | all | `DUPLICATE TARGET DATABASE FOR STANDBY FROM ACTIVE DATABASE` (default, detached job) |
| `restore_service` | **19c and later only** | standby controlfile and datafiles are pulled over the network with `RESTORE STANDBY CONTROLFILE FROM SERVICE` and `RESTORE DATAFILE ... FROM SERVICE`, in resumable batches |
| `backup_restore` | all (manual style) | level 0 backup and archived logs into a shared staging directory, standby controlfile backup, restore on the standby, then `inc_rounds` incremental roll-forward rounds (`BACKUP INCREMENTAL FROM SCN`, `RECOVER DATABASE NOREDO`, new standby controlfile) |

Both new methods run as detached, multi-step, resumable jobs on the host where RMAN runs (same mechanism as the duplicate job:
the job survives a lost connection or a closed application; run the stage again to re-attach). Each step leaves a marker; when a job
failed, run the stage again and answer Yes to resume - finished steps (for example finished datafile batches) are skipped.
The source must be the primary. Stage 3 writes a full pfile, creates an spfile and starts the instance NOMOUNT.
`restore_service` has no incremental catch-up inside the tool: after the copy, the standby gets the redo from the primary through
Data Guard (archived redo from the start of the copy must still exist on the primary). `backup_restore` needs a directory that is
visible at the **same path** on both servers (NFS); the pre-flight probes it. The incremental rounds in `backup_restore` do
`shutdown immediate` and `startup nomount` on the standby build instance only.

**Not verified on a real database - check in a lab before production:**
- order and syntax of `SECTION SIZE ... USING COMPRESSED BACKUPSET` in `RESTORE ... FROM SERVICE`
- `SET NEWNAME ... TO NEW` plus `SWITCH DATAFILE` for OMF/ASM, and controlfile name conversion with `db_file_name_convert`
- `ALTER DATABASE CLEAR LOGFILE` on OMF/ASM names (a failure only prints a warning; standby redo logs are added again in stage 5)
- the RMAN error codes tolerated at the end of `RECOVER DATABASE` (RMAN-00571, 00569, 03002, 06054, 06025)
- the `CATALOG START WITH` / `SWITCH DATABASE TO COPY` path after the controlfile refresh in the incremental rounds
- RMAN restarting the instance inside one session

## Build source: an existing standby

Profile > "Build source" = `standby` and fill in the "Source standby server" box (plus its SSH password in the top bar).

- RMAN runs on the **source standby host** and connects as TARGET to the source standby, so the data copy does not read
  from the primary. Redo apply on the source keeps running unless you stop it yourself.
- The primary is still used lightly: standby redo logs, broker registration and redo shipping/FAL are set up there.
- tnsnames.ora entries for primary, new standby and source are written on all three servers.
- Pre-flight checks that the source is a PHYSICAL STANDBY with the same DBID and release, is mounted or open, can be
  logged in to as SYS, and (convert layout) that the convert pairs cover the SOURCE file directories.
- The SYS password must be identical on primary, source and the new standby.
- **Not confirmed:** the Oracle documentation that I checked does not confirm `DUPLICATE ... FOR STANDBY` with a standby
  as TARGET (the 11.1 Data Guard guide says it is not possible; third-party articles describe plain clones from a
  standby for 11.2+). Pre-flight shows a WARN for this. Test it on your release in a lab first.

## Release handling

Pre-flight reads the release of the source database (`v$instance`; 26ai reports 23.26) and every stage builds its
commands from it. The rules live in `dgb/versions.py`; each entry names the release where behaviour changes and the
Oracle documentation it was taken from.

| release | what the application does differently |
|---|---|
| before 12.1 (11.2) | active duplicate sends image copies: `USING BACKUPSET`, `COMPRESSED` and `SECTION SIZE` are left out automatically; no FASTSYNC, no CDB handling |
| 12.1 and later | `USING [COMPRESSED] BACKUPSET`, `SECTION SIZE`, FASTSYNC, CDB/PDB handling |
| before 12.2 | `SHOW CONFIGURATION` heads the member list with `Databases:`; later releases print `Members:` (both are parsed) |
| 12.2 and later | password files are 12.2 format; the application never passes `FORMAT` or `IGNORECASE` |
| 19c and later | `RESTORE ... FROM SERVICE` build method is offered (RMAN has it from 12.1; 19c is the application's policy) |
| all releases | `ADD DATABASE <db> AS CONNECT IDENTIFIER IS <alias>;` without `MAINTAINED AS` (deprecated in 11.1, rejected by 26ai) |

The test suite runs the whole build against fake Oracle tools for 11.2, 12.1, 12.2, 18c, 19c, 21c and 26ai. The fake
`dgmgrl` and `rman` reject syntax that the simulated release rejects, so a clause that is wrong for a release fails the tests.
Fake tools check syntax only; they do not replace a lab run on each release.

## Security notes

- The SYS password is sent on stdin to the remote script and is never written to disk or put on a
  command line. One exception: `orapwd password="..."` shows it in the process list for an instant.
- SSH passwords and the SYS password are not stored. Generated scripts contain no secrets.
- The TDE wallet is copied in memory through the PC. Only FILE keystores with a non-local AUTO_LOGIN wallet
  are copied automatically; PASSWORD and LOCAL_AUTOLOGIN wallets block the build unless TDE mode is `manual`.
- Standby preparation refuses an already mounted/open database. Logical conversion and incremental restore
  intentionally restart the standby as described above. Edits to tnsnames.ora, listener.ora and sqlnet.ora sit
  between `# DGB BEGIN` / `# DGB END` markers and a `.dgb.bak.<timestamp>` backup is made first.
- Log files: `%APPDATA%\DGBuilder`, with passwords masked.

## Adding another standby

A primary that already has a standby can get another one. Use a new profile (Save as...) and put the new server in
Quick start.

- Detect reads `DG_CONFIG` of the primary and proposes names that no existing member uses.
- Pre-flight lists the existing members and warns when the chosen `DB_UNIQUE_NAME` is already one of them.
- Stage 5 clears the redo transport destinations that came to the new standby with the primary's spfile; the broker
  refuses a new member that has them (ORA-16698) and creates its own.
- Stage 6 adds the new database to the existing broker configuration. The other standby is not changed.

## Known limitations

- Most workflows were developed against fake Oracle tools (see `tests/fakeora.py`); real-database runs are listed under
  Requirements, Tested environments. This revision adds portable tests and was checked on Windows; see REVIEW.md.
- The equivalent PyInstaller build was checked on Windows; the batch file's fresh-venv installation path
  was not independently exercised.
- The protection mode, logical standby, detached job and source-standby features were tested only against the same fake tools.
- A failed duplicate leaves files behind on the standby that you must clean up. It cannot be resumed.
- No Oracle Restart / srvctl automation (a hint is printed). Read-only Oracle homes are not handled.
- Font: Segoe UI is used when present; no font file is bundled.

## Verify in the lab

- RMAN `SET parameter=value` form inside DUPLICATE on your release.
- `dgmgrl` password connect through stdin (`connect sys/"pw"@alias`).
- The `orapwd` argv exposure is acceptable in your environment.
- TDE wallet copy, if you use TDE.
- Protection mode: `show database 'x' 'LogXptMode'` output parsing, and `V$ARCHIVE_DEST_STATUS` columns
  (`DB_UNIQUE_NAME`, `SYNCHRONIZATION_STATUS`) on your release.
- Logical standby: `REMOVE DATABASE ... PRESERVE DESTINATIONS` (documented for current releases, not checked on 11.2, where
  readiness blocks), that DB_NAME is updated in the spfile by the conversion, the `V$LOGSTDBY_STATE` and
  `DBA_LOGSTDBY_PROGRESS` columns used by the status panel, and how a stopped SQL Apply shows in `V$LOGSTDBY_STATE`
  (the tool treats an empty result as "not running").

- Detached job: `setsid`, `mkfifo`, `timeout`, `nohup` exist on the server; `/proc/<pid>/cmdline` is readable; the job
  survives logout (logind `KillUserProcesses`); the fifo hand-over of the SYS password works with your `sudo` setup.
- Source standby: `DUPLICATE ... FOR STANDBY` with a standby as TARGET on your release; `V$DATAGUARD_STATS` 'apply lag'.
- Planner numbers against a real copy rate.

## Tests

    pip install -r requirements-dev.txt
    python -m pytest -q

Linux is required for the fake Oracle integration suite (bash, /proc, setsid, perl and shellcheck).
Those tests are explicitly skipped on Windows. The portable regression suite tests theme rendering,
worker lifecycle, profile validation, secret masking and error paths without contacting a server.


## Quick start: detect everything

On the Profile tab enter the primary address, the standby address, an SSH user (root works) and its password, then press
**Detect everything**. DG Builder reads, read-only, from both servers:

| Value | Source |
|---|---|
| ORACLE_SID, ORACLE_HOME, OS owner (`Run as`) | running `pmon` processes, `/etc/oratab`, Oracle inventory |
| Listener name, home, TNS_ADMIN and **port** | running `tnslsnr` processes and the sockets they really listen on (never a default) |
| GRID_HOME, ASM SID | the `asm_pmon` process |
| DB_UNIQUE_NAME, layout (OMF/convert), destinations, sizes, channels | the primary database itself |
| Standby SID and DB_UNIQUE_NAME | **proposed** (primary SID with the next number); change them if you prefer |

Items that cannot be read are reported as WARN/FAIL in the result window. After detection enter the SYS password and run
Pre-flight. Spin boxes and drop-downs ignore the mouse wheel unless focused, so scrolling the page cannot change a value.

## Interface

* Home page with tiles, navigation rail on the left, Ctrl+1 to Ctrl+7 switch pages.
* Profile page shows only Quick start; **Review and edit details** opens every field (it opens by itself after Detect).
* SYS password is always visible; SSH passwords sit behind **SSH passwords** (Detect fills them from the Quick start password).
* Theme tokens live in `dgb/theme.py`; `tests/test_theme_contrast.py` enforces WCAG 2.1 AA contrast (4.5:1 text, 3:1 input borders) in both themes.

### Adaptive style

DG Builder follows the system it runs on (`dgb/theme.py`, `native_style_for`):

| System | Controls |
|---|---|
| Windows 11 (build 22000+) | Qt `windows11` style, light and dark |
| Windows 10, 8, 7 | Qt `windowsvista` style (the system look); in dark mode the built-in Fluent style |
| macOS | Qt `macos` style |
| Linux | Fusion with the built-in Fluent rules |

Light/dark follows the system setting unless chosen in the header. The **System controls** check box switches to the built-in Fluent style.

### SSH layer tests

`tests/test_ssh.py` runs the SSH transport against an in-process SSH server: lost connections, late output, timeouts,
cancel, partial file transfers, parallel use of one connection and host key handling.

## Repositories

This project is developed in `DBHUB-ORACLE/DATABASE` (folder `APP/dg_builder_updated`) and mirrored automatically to `mghafari94/oracle-dg-builder` by a GitHub Actions workflow on every change.
