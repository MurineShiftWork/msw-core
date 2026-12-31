# msw-core

[![PyPI](https://img.shields.io/pypi/v/msw-core.svg)](https://pypi.org/project/msw-core)

Murine Shift Work acquisition stack: CLI, hardware drivers, session hooks, and task logic.

Provides the `murineshiftwork.cli`, `murineshiftwork.hardware`, `murineshiftwork.hooks`,
and `murineshiftwork.logic` namespace sub-packages. Installs the `msw` / `murineshiftwork`
CLI entry points.

Part of the [MurineShiftWork](https://github.com/MurineShiftWork) namespace package ecosystem.

## Running a session

```sh
msw run --setup <setup> -s <subject> -t <task> [--mode MODE] [-cd DIR] [-f FILE ...]
        [-ts KEY=VALUE ...] [--meta KEY=VALUE ...] [--simulate [--push]]
```

**Config.** A run reads a schema 3 config: the config tree (`-cd DIR`, else the host
file's `paths.config`), the run's own files (`-f FILE`, repeatable, recorded in
`run.json` with their hashes and as provenance `cli:-f[n]:<file>`), or both. Every
file is read and its machines, setups, subjects, tasks and procedures are found by
name. The tree carries its alias table and migration map in `.msw/aliases.yaml` and
`.msw/map.yaml`; a run from `-f` files alone names the alias table as one of them
(`-f <tree>/.msw/aliases.yaml`). A v2 config tree is refused by every command except
the migrate tools: `v2 config tree: run msw config migrate`. A file a config file
references (a camera config) is found relative to the file that names it; a
reference that is not found names the path looked for.
Every config file and the host file declare `schema_version: 3` (read as 3.0) or a
quoted `"3.<minor>"`; a file of a newer minor than this msw reads is refused in one
line (`<file>: schema 3.<N> needs a newer msw (this one reads up to 3.<M>); upgrade
msw`). Files of a tree may declare different minors: the run records the highest in
`run.json` (`config_schema_minor`) and the session file, outside the payload hash.

**Subject.** `-s` names the subject by its key in the config
(`subjects.<subject_id>`), by its folder name, or by one of its `identity.aliases`;
each selects one subject, and an unknown name is refused with the nearest one. The
folder name is built from the key and the identity fields the run's namespace
declares (`seq001` with `animal_id: m0001`, `tag_id: '001'` builds `seq001_m0001_001`
under the built-in `msw` namespace); it is never stored. The session is written under
the folder name, tasks receive it as `subject`, and the session YAML records the key
and fields as `process.subject_ids`. State is recorded under the key
(`state/<subject_id>.yaml`).

**Namespace.** The setup or its machine names the namespace that builds the run's
folder names and checks its subject: `setups.<s>.namespace`, else
`machines.<m>.namespace`, a built-in name (`msw`, `msw@4.4`) or a spec file relative
to the file that names it. A later `-f` file or bundle replaces it (the start summary
lists it with the essential overrides). A run whose setup and machine name none is
refused, as is a malformed spec, in one line. The subject is checked against the
namespace before the run resolves; the run carries the spec, `run.json` holds it
(`resolved.namespace`) and the session YAML records its name, version, source and
sha256 (`process.namespace`). A bundle carries the spec: a spec file as an entry, a
built-in one as `namespace`, so the executing host builds the folders with it.

**Host.** Paths, service endpoints and secrets come from the host file
(`MSW_MACHINE_CONFIG`, else `~/.msw-machine.yaml`); `--host-set KEY=VALUE` sets one
for this run. `--host TYPE` attaches to a host acquisition (Open Ephys) at the host
file's `services.<TYPE>.url`; an address in `--host` itself is refused.

**Settings.** `--mode MODE` picks the task's mode (or a procedure's preset); `-ts
KEY=VALUE` (repeatable) sets one setting above every config level, as a schema 3
settings path with or without `settings.` (`stop.max_trials.value=200`,
`barcode.bit_duration_s=0.03`) or as the task package names it (through the alias
table). A value of the wrong kind, or an unknown key, is refused in one line with the
nearest schema 3 path. `--meta KEY=VALUE ...` and `--meta-experimenter` add metadata
to the acquisition manifest.

**Valves.** A procedure's valve list (a flush preset's `valves`, or `-ts
VALVE_NUMBERS=...`) may name only valves the setup's box declares; any other is
refused at bind in one line naming the valves, the box, the machine and where the
list came from, e.g. `flush valves [2, 6, 7] are not on box box-1 of rig-a (preset
seq_fill); the box declares [1, 3]`. Without a list a flush opens every declared
valve.

**State.** Subject state and valve calibrations a run writes go to the tree's
`state/` files (`--state-to DIR` elsewhere); `run.json` records where they went
(`state_write`) and what chose it (`state_write_from`).

Removed flags are refused with a one-line pointer to their replacement: `--v3`,
`--v3-file`, `--v3-migrate`, `--task-mode`, `-m`, `-b`/`--port-bpod`,
`-p`/`--port-pulsepal`, `--port-scale`, `--port-stage`, `-ct`/`--config-file-task`,
`-cc`/`--config-file-camera`.

**One session per setup.** `msw run` holds `~/.murineshiftwork/locks/<setup>.lock`
(YAML: `pid`, `host`, `started_at`, `setup`, `session_container`) from before the
first device opens until it exits, normally or on an exception. A lock held by a
live process on this host, or by another host, refuses the run. A lock left by a
dead process means that session was killed: the run warns, resets the setup's
camera groups whose backend implements `ResettableCameraBackend` (each camera saves
what it recorded), marks that session's `running` acquisitions `interrupted`, then
takes the lock. A simulated run takes the lock too and refuses a live one, but
leaves a dead session's lock in place (it resolves no cameras to reset) and runs
without one.

**Prechecks.** Once the run is bound and before any session file is written or a
host acquisition attached, every device and service the run needs is checked in
parallel, each within its own timeout, and printed as one table (device, check,
result, time, detail): each serial device the run opens is opened and closed once
(the others of the setup only looked for), the sound device a task turns on is looked
up by name, each camera group the run starts is configured by its backend and each
camera agent it names is asked for its status, Open Ephys answers `/api/status`,
other services with an address (labwatch) accept a connection, the data dir is
written to and has space (below 1 GB fails, below 20 GB warns), and each secret the
run uses is found. A required check that fails refuses the run in one line
(`--debug` runs anyway, with a warning); an optional one warns: a service such as
labwatch, Open Ephys when the run does not attach, a camera under `camera_failure:
continue`. `run.json` records the table as `prechecks`, outside the payload hash.
Under `--simulate` the devices, the sound device, the cameras, a host attach and the
services pass as `simulated` without being opened or contacted. `msw hardware check`
runs the same checks without a run.

**`--simulate`** opens no hardware, the sound device included (cues are not
played): every device the task requires
(`required_devices`) is a stand-in, also one the setup lacks; no camera group
starts and `CameraSession` refuses real camera backends; a `Stimulation` that
connects its own PulsePal gets a `SimPulsePal`. A task that asks for video gets a
simulated `CameraSession` from `CameraSession.from_run`: it lists one stand-in
`with_video` group, so a task that requires a camera runs, but starts and records
nothing; the log says video recording is off. A simulated run contacts no service:
no Open Ephys status, no LabWatch connect, and its hooks get no services, so the
session is not pushed. `--push` opts a simulated run into its services (not Open
Ephys): the connect check runs and the hooks push the session, which the record marks
as simulated.

**`record_video: false`** starts no `with_video` camera group and gives the
deprecated `make_camera_client` no camera config; `record: always` groups still run.

**Acquisition status** in `session_manifest.yaml` at exit: `complete` (the task ended
by itself), `stopped` (the operator ended it, Ctrl-C), `aborted` (the task or the
session raised). `running` left behind means the process died; the next run on the
setup sets it to `interrupted`.

Every session's `.msw.session.yaml` holds the resolved `task_settings`; a task may
overwrite the section.

Exit codes: `0` completed, `1` failed (including a Bpod that does not connect and a
setup in use), `3` completed degraded: the task asked for video (`record_video` on,
or a camera session of the task holding a `with_video` group), `camera_failure:
continue` let the run go on, and no camera recorded; `4` completed with partial
camera loss: same conditions, but at least one camera recorded and at least one
requested camera did not (lost: failed at preflight or at start, or its stop did not
save a recording, e.g. 0 frames). The log warning names the lost `group/camera` units.
A camera whose stop saved its recording but that the health watch saw failing (gaps,
a stalled agent) recorded with gaps, not lost: the log and `outcome.cameras.gaps` name
it, and it does not change the exit code. `--simulate` and runs
without video exit `0`. `130` stopped by the operator (Ctrl-C), wherever it landed:
before the task started, during it or during the shutdown; it takes precedence over `3`
and `4`, and the camera record keeps the camera outcome. A run that ended by itself
never exits `130`.

## Checking the cameras of a setup

```sh
msw cameras check (<setup> | --setup <setup>) [--task <task> [-s <subject>]]
        [-cd DIR] [-f FILE ...] [--host-set KEY=VALUE ...] [--dry-run] [--json]
```

The config is read as `msw run` reads it; with `--task` the groups come from the
run that task would resolve for the subject (default `_test_subject`). Only the
secrets the cameras use (the camera agents' token, `services.camera_agents.token`)
must be set on this host; another service's secret is not bound for the check.
`--dry-run` stops after resolving and contacts nothing: it lists each group with its
backend, units, camera agents and their addresses on this host, and the secrets
bound for them (name and source, never the value); exit `0` when the config
resolves, `2` when it does not.

Loads, configures and preflights the setup's camera groups through their backends and
never records; no Bpod or other device is needed. Without `--task` every group is checked;
with it, only the groups a run of that task starts (`record: always` groups, and the video
groups when `record_video` is on, narrowed by `record_cameras`). The `camera_failure` policy
is not applied: every camera is listed with its group, backend and version, `hw_id`, state
and error, and the backends are closed afterwards.

Exit codes: `0` every camera ready, `1` a camera missing or failed, `2` a config error
(unknown backend, settings the backend refuses, missing RCE ensemble YAML or Bonsai
executable).

## Valve actions and calibrations

```sh
msw action --setup <setup> <bpod> (valve_pulse | valve_flush) valve_id=N
        [duration_s=S | volume_ul=UL] [n_pulses=N] [inter_pulse_s=S]
        [-cd DIR] [-f FILE ...] [--host-set KEY=VALUE ...] [--simulate]
msw calibration plot [--setup <setup> | --machine <machine>] [--out DIR] [-cd DIR] [-f FILE ...]
```

Both read the config as `msw run` reads it. `msw action` binds the setup on this host
(machine and setup levels, no task): the Bpod is the device the setup uses as `bpod`
(named by role or device name), opened at its `port` or `port_by_path`; the valve
must be one the setup's box declares, so a valve the box lacks never opens;
`volume_ul` becomes an open time through the valve's calibration in force, the one a
run uses. A live session on the setup refuses the action (the setup lock is held
while the valve runs). `--simulate` prints the action and opens nothing; only a real
action needs the Bpod's device link. Refusals are one line (`msw action refused:
...`, exit `1`); the removed `-b`/`--port-bpod` names its replacement (exit `2`).

Valve calibrations are state: `state/machines.<machine>.yaml` holds them
(`machines.<m>.boxes.<b>.valves.<n>.calibration`) and `machines/<m>.yaml` only
declares each valve (`valves: {<n>: {}}`). `msw calibration plot` writes one PDF per
box with calibrated valves (`<machine>.<box>--<time>.pdf`): the points and the
curve a run uses (the stored fit, else a fit of the points), each valve labelled
with its date and source. It needs no host file of that machine. A calibration is
measured by a run of a calibration procedure (`msw run -t
_calibration_liquid_static`); its result is a state update of that run and goes
where the run's state goes (`--state-to`). A simulated run records the update in
the session and never applies it (`state_apply` lists it as `not applied:
simulated run`).

## This machine's host file

```sh
msw init [--machine <m>] [-cd <tree>] [--data <dir>] [--path NAME=VALUE ...]
        [--service SERVICE.KEY=VALUE ...] [--camera-agent AGENT=URL ...]
        [--secret SERVICE.KEY=NAME ...] [--state-write tree|return] [-o FILE] [--force]
```

Writes the schema 3 host file (`MSW_MACHINE_CONFIG`, else `~/.msw-machine.yaml`):
`machine`, `paths` (`config` from `-cd`, `data`, others), `services` (endpoints, and
`camera_agents.<agent>.url` per camera agent), secret references and
`policy.state_write`. A bare `msw init` on a terminal asks for the machine, the tree
and the data directory. It says whether the tree it names defines the machine.

A secret's value is never written. `--secret labwatch.token=labwatch_token` writes
`{secret: labwatch_token}`, and the file ends with how to define the secret on this
host (`secrets.<name>: {file: PATH}` or `{env: VARIABLE}`); a secret-like key given a
value with `--service` is refused. The file is validated as a run reads it before it is
written, and is never written inside a config tree (the one `-cd` names, a tree
migrate wrote, or a v2 tree): the tree is shared, a host file is per host. An existing
file is kept unless `--force`.

## Checking and inspecting the config

```sh
msw config validate [--setup <setup>] [-t <task> [-s <subject>] [--mode <mode>]]
        [-cd DIR] [-f FILE ...] [--json]
msw config show --setup <setup> [-t <task> [-s <subject>] [--mode <mode>] [-ts K=V ...]]
        [--key <key>] [-cd DIR] [-f FILE ...] [--json]
msw config where <key> [-cd DIR] [-f FILE ...] [--json]
```

The three read the config as `msw run` reads it (the tree from `-cd` or the host
file's `paths.config`, then the `-f` files) through the run's own loader and resolve,
and bind nothing: they work for any machine's setup, on any host.

`validate` reports every problem it finds, one per line with its file and line, and
exits `1` on any. It checks each file on its own (YAML, `schema_version`, sections,
the single-owner rule); when every file passes, the whole document (names defined
twice, protected keys, endpoints, shapes, the models and the installed packages'
claims), the task packages against the alias table, and a check run of every setup
(devices, `uses`, the camera configs referenced). With `-t` it also resolves every run
of that task on those setups and on every subject (or `-s`), as `msw run` would,
including settings the task would not see. A later stage runs only when the earlier
one passes, so one broken file is not reported again as every name it defines.

`show` resolves the run `msw run` would resolve (without `-t`: the setup's check run,
machine and setup levels), prints the config schema version it was resolved from
(`config schema 3.<minor>`, the highest any file declares), every value with the
level, file and line that set it, and then the table of essential parameters a later level overrode, as the run
prints it at its start. `-ts` values show as level `run`, `cli:--set`.

`where` lists every file and level that writes a key, and the task packages'
defaults. The key is given as `show` prints it (`settings.tasks.sequence.reward.amount`),
without `settings.` (`barcode.bit_duration_s`), relative to a task's block as `-ts`
takes it (`stop.max_trials`), or as a file writes it
(`tasks.sequence.settings.reward.amount`, `machines.rig-a.devices.bpod.port`). A value a
later `-f` file replaced says so. Exit `1` when nothing writes the key.

```sh
msw config bundle --setup <setup> -t <task> [-s <subject>] [--mode <mode>] -o FILE
        [-cd DIR] [-f FILE ...]
```

`bundle` writes one run's config into one file that `msw run -f FILE` takes alone:
every file the run reads (the tree and `-f` files its values or the values they
replaced come from, the tasks and procedures its owners name, the subject's state
files, the camera configs its devices reference) with its tree label, the alias
table and the map, each with its sha256. A run from it reads no tree (the host file's
`paths.config` is not used), refuses a text that does not match its hash, resolves to
the same payload hash as the run from the tree (`source.kind: bundle`), and returns
its state updates instead of writing them. It is refused with `-cd` or other `-f`
files. The mode and `-ts` stay arguments of the run.

```sh
msw config check-subjects [--v2 DIR] [--golden DIR] [--data DIR] [--namespace REF]
        [-cd DIR] [-f FILE ...]
```

`check-subjects` checks that every subject builds the folder name it had: for each
source given (a v2 tree's subject files, a v2 resolved-settings baseline, the folders
of a data directory, listed and not read), each name must be the folder name a
subject of the config builds. A name the namespace splits into a key of the config,
or whose subject `id` migrate kept, that the subject does not build is a mismatch
(exit `1`), as is a subject that builds no name; any other name (archived subjects,
test folders) is counted as not in the tree. It runs no setup, so the namespace is
`--namespace` (a built-in name or a spec file), else the one the config's machines
and setups name; a config naming several needs `--namespace`.

`msw config upgrade`, `msw config migrate-subjects` and `msw configs` worked on the v2
layout only and are retired: each prints one line pointing to `msw config migrate`.

## Tasks and their modes

```sh
msw tasks list [--filter <text>] [-cd DIR] [-f FILE ...]
msw tasks modes <task> [-cd DIR] [-f FILE ...]
msw tasks defaults <task>
```

They work with the installed task packages alone. With a config (`-cd`, the host
file's `paths.config`, `-f` files, read as `msw run` reads them), `list` marks a task
the config defines settings for `[config]` and one its alias table cannot run
`[not in the alias table]`, and lists the tasks the config defines that are not
installed. A package's modes and defaults are its level 0, `task.v3.yaml` next to the
task's code (a package without one: its v2 `task.yaml`), which `msw run` and
`msw config equivalence` read too. `modes` lists the package's modes with the keys each
sets as the package names them, and the modes the config defines (`tasks.<task>.modes`, a procedure's
`procedures.<p>.presets`) with file, line and schema 3 keys; a mode both define
applies the package's with the config's on top. `msw tasks init-configs` copied v2
task overlays and is retired. `--filter` has no short form: `-f` is a config file, as
in `msw run`.

## Setups and subjects

```sh
msw setup list [--filter <text>] | show <setup> | new <setup> --machine <m> [--use ROLE=NAME ...]
msw subject list [--filter <text>] | show -s <subject>
msw subject new -s <subject_id | folder name> [--field NAME=VALUE ...] [--project P]
msw subject set-state -s <subject> -t <task> KEY=VALUE ...
        (each: [-cd DIR] [-f FILE ...])
```

`list` and `show` read the config as `msw run` does and name the file and line that
defines each setup or subject, and a subject's folder name; `subject show` also prints
its state, the `state/` file it comes from and its revision. `-s` takes the key, the
folder name or an alias, as in `msw run`.

The writers change the config tree only, never the host file or an `-f` file:
`setup new` and `subject new` write one new file (`setups/<name>.yaml`,
`subjects/<subject_id>.yaml`) after loading the tree with it (and, for a setup,
resolving its check run), so a file that would not load is not written. A new subject
takes its identity fields from `--field NAME=VALUE`, or from a folder name given as
`-s`, which the namespace rule splits into the key and the fields; the subject is
checked against the namespace before it is written. The subject commands run no
setup: their namespace is `--namespace`, else the one the tree's machines and setups
name (several: folder names are not shown or looked up until `--namespace` is given).
`subject set-state` changes a subject's state the
way a run with `--state-to tree` does: updates based on the subject's state revision,
applied under `state/.lock` to the `state/` file holding the subject; KEY is a dotted
path in the task's state (`curriculum.levels.default.level=4`), and a block that holds
`updated` gets it set to now. Each writer refuses in one line when where it would
write is not clear: `-f` files given, a name the config already defines, a file that
exists, or a subject whose state is outside `state/`. `setup create`, `setup rename`,
`subject add`, `subject rename` and `subject remove` say what replaces them.

A tree written by `msw config migrate` is regenerated by `msw config migrate --update`,
which refuses files it did not write: a setup or subject added with `new` has to move
into the v2 files or the map before the next update. A v2 valve calibration records no
substance, so migrate labels it with its port's reward substance and marks it
`provenance: {source: migrated}`; `--update` relabels such a calibration when the map's
port line names another substance. A calibration a run measured (`source: procedure`)
or one entered by hand (`manual`) keeps its substance.
Migrate writes `namespace: msw` on every machine (`--namespace NAME` for another
built-in) and keys each subject by its subject id: that namespace's rule splits the
v2 name (the folder name) into the key and the identity fields and must build the
name back, otherwise the subject is refused; the subject's `id` stays the one derived from the v2
name. `--update` moves state a tree holds under a v2 name to
`state/<subject_id>.yaml`, content unchanged.

## Rig sign-off commands

Commands for checking a rig PC (Windows or Linux) without starting a run. Each
prints a table, or JSON with `--json`, and has the exit codes listed below it.
The config itself is checked with `msw config validate` (above).

### `msw hardware check`

```sh
msw hardware check (<setup> | --setup <setup>) [--task <task> [-s <subject>]]
        [-cd DIR] [-f FILE ...] [--host-set KEY=VALUE ...] [-o DIR] [--json]
```

The prechecks of `msw run` (see "Running a session"), for a setup, without starting a
run; the config is read as `msw run` reads it. Without `--task` every device and
service of the setup is checked (every serial device opened and closed, every camera
group and agent); with it, what a run of that task needs (its required devices, its
sound device, the cameras it starts). A device link this host lacks, or anything else
that stops the setup from binding here, is a failed row instead of a refusal. `--json`
prints the `prechecks` block `run.json` would record.

Exit codes: `0` no required check failed, `1` a required check failed or the setup
cannot be bound on this host, `2` a config error.

### `msw cameras reset`

```sh
msw cameras reset --setup <setup> [-cd DIR] [-f FILE ...] [--json]
```

Ends recordings that a dead session left running on camera units (an RCE Pi keeps
recording when the process that started it dies). Per camera group the backend is
loaded and configured as in `msw cameras check`; a backend implementing
`ResettableCameraBackend` (msw-plugin-api) is asked to `reset()`, which saves and
ends whatever its units are recording and reports each camera. Backends without it
are listed as `no reset`. A group that fails to load does not stop the others.
When every camera reset, a lock left on the setup by a dead session on this machine
is removed and that session's `running` acquisitions are marked `interrupted`; a
live session's lock is never touched.

Use: when a sign-off or `cameras check` finds a camera busy, or after a crashed
session. Exit codes: `0` every reset camera ok, `1` a camera failed to reset, `2` a
config error or an msw-plugin-api too old to have `ResettableCameraBackend`.

### `msw doctor`

```sh
msw doctor [--setup <setup>] [--skip-hardware] [-cd DIR] [-f FILE ...]
        [--host-set KEY=VALUE ...] [-o DIR] [--json]
```

One report of `ok`/`warn`/`fail`/`skip` checks: Python and platform; msw-core and the
distributions registering `msw.*` entry points, with versions; every `msw.*` entry
point loads; the extras of each task package whose packages are missing (`qt`, `rce`,
...: a task using one aborts at start); the host file readable and valid; the schema 3
config, read as `msw run` reads it, loads (with its schema version) and holds the host's machine (and the
setup's, which must be this host's); the namespace the setup's runs use (the setup's,
else its machine's; without `--setup` the host machine's) and where it is named, a
run naming none failing; every `{secret: <name>}` the host file and the
machine reference is defined on this host, and a defined secret nothing references
warns; msw-open-ephys installed when the machine declares an `openephys` service.
With `--setup`, unless `--skip-hardware`, it then runs `msw hardware check` of the
setup (one line per check) and `msw cameras check` of the setup.

Use: after an install or update, and per rig with `--setup` as the sign-off check;
`--skip-hardware` when a session is running on the rig. Exit codes: `0` no check
failed, `1` a check failed, `2` the config or the setup not found.
