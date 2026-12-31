# Runner Monitor

A local-first GitHub Actions self-hosted runner dashboard for macOS, with read-only monitoring of Linux and Raspberry Pi hosts over SSH. Uses Python 3.10+ and the standard library only.

## Features

- Automatic discovery of configured runners, macOS LaunchAgents/LaunchDaemons and common runner directories; additional roots supported.
- Active, listening, stopped and unknown process states; current job, elapsed time, recent completions, CPU (% of one core), RSS and descendant process count.
- Optional GitHub CLI integration: GitHub-reported online/busy state, repository-wide queued workflow counts, up to 30 queued runs with links and wait ages.
- Persistent SQLite history: CPU, memory and sampled utilization charts from 24 hours to two years, including aggregate workload; per-repository success rates and mean job duration; availability transition history.
- Optional macOS Notification Center alerts for observed runner availability changes.
- Read-only remote snapshots over authenticated SSH, with host connectivity and last successful update time.
- Optional start, stop and restart controls for the current user's standard macOS Actions LaunchAgents.
- Persistent monitor service, installer/uninstaller, and a separate anonymous, read-only aggregate JSON endpoint for Homepage.

No ntfy integration. No Python packages, database server or JavaScript framework to install.

## Quick start on a Mac

Requires Python 3.10+ (Homebrew Python is fine). If you want GitHub API integration, install and authenticate the GitHub CLI under the same user account:

```bash
brew install gh
gh auth login
```

Clone and install the monitor's own per-user LaunchAgent. Do not use sudo.

```bash
git clone https://github.com/mrjrask/runner_monitor.git
cd runner_monitor
bash install.sh --github --manage --notify
open http://127.0.0.1:8768/
```

All three flags are optional. Without them the dashboard is read-only, uses local information and displays alerts inside the application. The installer never installs, registers or starts a GitHub runner.

To run the monitor in the foreground instead:

```bash
python3 runner_monitor.py --github --manage --notify
```

Stop the foreground monitor with Control+C. Avoid running a foreground instance on the same ports as the service. Use --port and --summary-port to change them, or --summary-port 0 to disable the metrics listener. The dashboard refreshes every two seconds; local polling defaults to three seconds.

## Configuration and service

Configuration is stored in ~/.config/runner-monitor/config.json. See examples/config.example.json. An example for a Mac with runner installations in a custom parent directory and a Raspberry Pi SSH alias:

```json
{
  "root": ["~/github-runners"],
  "remote": ["cm5"],
  "github": true,
  "manage": true,
  "notify": true,
  "port": 8768,
  "summary_port": 8769,
  "interval": 3
}
```

If a dedicated repository runner shows **Unknown project**, explicitly associate its installation directory with the repository:

```bash
bash install.sh --project "$HOME/actions-runner=owner/repository"
```

Repeat --project for additional runners. The mapping is persisted in the configuration and overrides automatic detection. Use this only for dedicated repository runners; previously unknown jobs from that same runner will be attributed to the specified project. Existing identified jobs are not overwritten.

The command-line equivalents are repeatable --root and --remote. Settings in the JSON file are defaults; CLI options override scalar values and append roots/hosts. Edit the JSON booleans to disable optional features. The service reads settings at startup.

```bash
launchctl print "gui/$(id -u)/com.mrjrask.runner-monitor"
launchctl kickstart -k "gui/$(id -u)/com.mrjrask.runner-monitor"
```

The service starts at user login and is restarted by launchd if it exits. It does not run before the user logs in. The dashboard remains available when its browser tab is closed. Logs are in ~/.local/state/runner-monitor/service.log and service-error.log. History is stored alongside them in history.sqlite3. The installer copies source into ~/.local/share/runner-monitor so the checkout may be moved.

If the shared process check fails, local runner status shows **Monitoring unavailable** and CPU, RSS, process count and current job become unavailable until the next successful check. The GitHub column continues to show its independently polled status. Failed checks do not record availability changes or resource samples, so they cannot create a wave of false offline/recovery alerts. Confirmed changes are recorded when monitoring resumes. Timestamped diagnostics in `service-error.log` identify timeouts, execution/decoding failures, nonzero exit codes (with bounded stderr), or an empty/unreadable process listing. Process command lines and process-list stdout are never logged.

To update after a new version is available:

```bash
git pull --ff-only
bash install.sh
```

Existing configuration and history are retained. The monitor service is restarted, not the Actions runner services.

## Remote hosts (Linux, Raspberry Pi, another Mac)

Install the read-only snapshot agent on each remote machine under the user who owns the runner. On the remote host:

```bash
git clone https://github.com/mrjrask/runner_monitor.git
cd runner_monitor
bash install.sh --agent-only
```

On the monitoring Mac, configure SSH key authentication and a trusted host key. For example, if cm5 is a configured SSH alias:

```bash
ssh cm5 'python3 ~/.local/share/runner-monitor/runner_monitor.py --snapshot'
bash install.sh --remote cm5
```

The remote command must use the same account that installed the agent. Add --root on the remote agent installation if runner folders are nonstandard; for example bash install.sh --agent-only --root ~/github-runners. Linux systemd service logs require permission to read the relevant journal; no sudo is used. A missing journal may mean unavailable job names/history even when the worker is active. Local runner processes and resource metrics still work. The monitor polls remote hosts independently using SSH BatchMode and strict host key checking; failed connections are marked unreachable, and prior runner statuses become unknown.

Remote runner controls are intentionally not supported: only monitoring. Remote hosts must be trusted because they supply their own telemetry.

## History and job statistics

A sample is stored every 30 seconds per observed runner. Complete half-hours older than two days are compacted transactionally into weighted sums and counts; existing samples are migrated without discarding their recorded averages. Samples, observed jobs and alerts are retained for up to 730 days. Select 24 hours, 7, 30, 90 or 180 days, 1 year (365 days), or 2 years (730 days). Charts use progressively coarser bins from five minutes to a day. Select All runners (aggregate) to see summed CPU and RSS and the average count of active runners at observed timestamps. Individual runner active percentage is the fraction of recorded samples with a worker, not exact wall-clock utilization. Gaps indicate missing measurements; aggregate totals can be partial when a runner is unobserved. Hover or tap a Workload chart to inspect a time bucket, its CPU, memory and activity averages, and the number of recorded observations. Keyboard users can focus a chart and use the arrow keys, Home, End or Escape. Empty periods are explicitly identified rather than estimated. History previously deleted under the old retention policy cannot be restored. Log-derived job history is deduplicated; older jobs that were never observed are not backfilled from GitHub. Success rate is successful completions divided by observed completions; mean duration includes only completions with a matched start. CPU values may exceed 100% because they sum process percentages. Linux ps CPU is a process-lifetime average, not an instantaneous measurement. RSS includes shared pages and is not unique physical memory.

Availability changes are recorded in the dashboard, and optionally sent to macOS Notification Center (subject to OS notification permissions). Notifications do not require an open browser.

## CPU temperature and thermal state

On Apple Silicon, install the optional read-only sensor utility under the same user account as the monitor:

```bash
brew install macmon
macmon pipe -s 1 -i 500
```

Runner Monitor automatically detects it and reads the average CPU sensor temperature from one JSON sample. No additional daemon, network endpoint, or sudo permission is needed. The older `osx-cpu-temp` utility remains a fallback. Because these utilities use hardware-specific interfaces, readings may be unavailable on unsupported machines or OS versions.

The dashboard reports macOS thermal pressure using the native Foundation thermal state (Nominal, Fair, Serious, or Critical). It displays the legacy `pmset` CPU speed-limit percentage only when the operating system provides one. A normal thermal state does not imply a measured 100% speed limit; clock speeds can change for unrelated reasons.

## Runner controls

Enable --manage only on a trusted local account. Actions are limited to discovered current-user actions.runner.* LaunchAgents. The UI asks for confirmation and the server rechecks the worker process and known GitHub busy status. It refuses stop/restart if a worker is active or process state is unavailable. There is an unavoidable race between that check and a newly assigned job; stop/restart only when you know the runner is idle and can tolerate an interruption. System daemons and remote runners are read-only. No arbitrary commands, runner registrations, GitHub mutations or job cancellation API are exposed.

## Homepage

The dashboard binds to loopback only. Its separate summary listener at http://127.0.0.1:8769/api/summary exposes only aggregate counts, not private repository names, paths, logs or runner controls. See examples/homepage.yaml for a ready-to-merge Custom API widget configuration ([Homepage documentation](https://gethomepage.dev/widgets/services/customapi/)).

For Homepage on another machine, use an SSH tunnel. For example, run on the Mac (assuming the Linux host is an SSH alias named cm5):

```bash
ssh -NT -o ExitOnForwardFailure=yes -R 127.0.0.1:8769:127.0.0.1:8769 cm5
```

The widget URL is then http://127.0.0.1:8769/api/summary from the Linux host. If Homepage runs in Docker, its server must be able to reach the forwarded socket (e.g. Linux host-network mode or a deliberately configured tunnel on its Docker network). A regular bridge-network container's loopback is not the host's loopback. Do not expose the management dashboard to the network. No network configuration is changed by the installer.

## Uninstall

From the checkout or installed directory:

```bash
bash uninstall.sh
```

This unloads and removes only the monitor LaunchAgent and its installed files. Configuration and history are preserved by default. To delete the monitor's data as well:

```bash
bash uninstall.sh --purge
```

Neither command touches registered runners or their work directories.

## Development and CI

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q runner_monitor.py monitor_features.py install.py tests
node --check dashboard.js
bash -n install.sh
bash -n uninstall.sh
```

CI checks syntax and runs unit/HTTP integration tests on GitHub-hosted macOS and Ubuntu with Python 3.10 and 3.13. The repository is public, so standard hosted CI is free and avoids executing outside PR code on private runner machines. See [GitHub billing](https://docs.github.com/en/actions/concepts/billing-and-usage) and [self-hosted runner security](https://docs.github.com/en/actions/reference/security/secure-use).

The process collector does not read runner credentials or expose process command lines. GitHub integration uses the current user's authenticated gh CLI and read-only API requests; the relevant runner and Actions permissions are required. Queue totals are repository-wide workflow runs, not a guarantee that a specific runner will receive a job. Local process status is not proof of GitHub connectivity. The dashboard is designed for a personal trusted machine, not as a multi-tenant or Internet-facing service.


## Shared Mac CI infrastructure

The companion `ci_guard.py` is also vendored in participating private repositories. It serializes guarded builds across the same macOS account with a kernel file lock at `~/.local/share/ci-host-locks/ci-build.lock`. It waits up to 90 minutes by default (`--wait-seconds`), so a queue of several repositories does not fail jobs that are only waiting; the 120 minute workflow timeouts include this wait and any time the queue is paused. Never delete the lock file while builds are running. This is cooperative scheduling, not a limit on unrelated applications or workflows that do not use the guard.

The guard checks the checkout, internal home volume and runner temporary volume for at least 10 GiB free before starting the build. It keeps the checkout's allowlisted Git-ignored build directories between runs so Xcode and SwiftPM build incrementally. Before and after the guarded command it cleans them only when a build volume has less free space than `low_free_gib` (default 25 GiB), when they exceed `max_cache_gib` (default 20 GiB), when their size cannot be measured, or when `keep_build_caches` is `false` in `~/.config/runner-monitor/ci-policy.json`. Set `keep_build_caches` to `false` to return to a clean build on every run. Participating workflows must check out with `clean: false` (then `git clean -ffd`), because `actions/checkout`'s default `git clean -ffdx` would delete the caches first. It does not delete simulator devices, Xcode archives, global caches or personal files. Transient cleanup failures are retried four times with exponential backoff; persistent failures produce an explicit warning and are retried on the next build, without masking the test/build exit status. The mandatory storage preflight can still stop a job if cleanup cannot free enough space. Forced termination may leave artifacts until the next guarded job. Logs outside the allowlist are retained until the repository's normal checkout cleanup.

The dashboard's **CI Build Configuration** shows the automatic N−1 policy, active worker count, shared build slot and lower guarded-command priority. Local administrators using `--manage` can expand **Advanced settings** to set a worker count (default and maximum: detected logical CPUs minus one, with a minimum of one). Legacy fixed worker settings are ignored on upgrade. A lower explicit `workers_override` is stored in `~/.config/runner-monitor/ci-policy.json`; saving the maximum clears the override and restores automatic mode. Guarded commands run with `nice -n 5` and their ordinary child processes inherit the lower scheduling priority. Runner listeners, unguarded steps and independently launched macOS services are not reprioritized. The count is loaded after acquiring the build lock. Participating workflows pass it to pytest-xdist, SwiftPM and Xcode build parallelism. This is not OS-level CPU affinity, does not guarantee an idle core, and does not change a running job. Simulator tests may deliberately use serial execution to avoid clones. Host statistics are sampled every 15 seconds or later and include CPU, memory estimates, available space for runner volumes, uptime and available thermal readings. CPU temperature is shown as unavailable if no compatible unprivileged sensor is installed.

## Register additional private runners

From this checkout, with GitHub CLI authenticated, run:

```bash
python3 register_runners.py apex hockey ironline riptide ski --configure-monitor
```

The utility checks admin access and private visibility, downloads the official ARM64 runner release once, and registers each new runner with a unique directory, name and repository label. Existing registrations are not replaced, and nonempty unregistered directories are refused. It requires 25 GiB free by default on the internal and destination volumes and rechecks before each installation. A failed registration may leave a directory requiring manual inspection. Only successful complete invocations update the monitor with the new mappings.

For a mounted APFS external SSD named CI-SSD:

```bash
python3 register_runners.py apex --base "/Volumes/CI-SSD/github-runners" --configure-monitor
```

Choose your actual volume name. The whole new runner and its checkout/work directory will reside on the external drive; simulator data and system temporary storage may remain internal. The utility refuses a missing mount. Keep the drive connected while the service runs. Existing runners are never moved automatically.



## iPhone and mobile dashboard

The same dashboard URL automatically switches to a touch-friendly card layout at widths of 600 CSS pixels or less. Cards show runner status, current job, live progress, CPU, memory, queued runs and latest result. Search, filters, expandable details and the lower monitoring tabs remain available. Desktop browsers retain the compact table. LAN access remains read-only, including on iPhone; no additional service or port is needed.

## Compact dashboard

The overview shows host health, runner totals and the persistent CI worker setting. The runner table presents one row per registration, with local and GitHub status, active job, CPU (percent of one core), RSS, repository queue and most recent observed result. Active runners and failures are prioritized by default; search, status filters and sorting remain selected during refresh.

Choose **View** on a runner to open its identity, management controls and recent service-log history. Choose **Close** or **Hide** to collapse it. The lower tabs switch between completed jobs, statistics, per-runner charts, queue details, alerts and remote hosts. Historical views share a range selector from 24 hours to two years. The dashboard continues to poll the local read-only APIs and uses the existing authenticated management endpoints; no runner service configuration is changed by the redesign.


## Storage management and runner service controls

The **Storage** tab shows the allocated sizes of each local runner installation, its verified checkout, candidate build caches, and diagnostic logs. The independent inventory thread samples approximately every five minutes; large checkouts may take longer to scan. It retains up to eight days of storage samples, displays seven-day free-space and cache charts, and combines estimated reclaimed bytes from CI cleanup and idle maintenance. These are allocated-byte estimates, not guarantees of APFS free-space changes.

The storage policy is shared with guarded workflows in `~/.config/runner-monitor/ci-policy.json`: default minimum free space is 10 GiB, warning threshold 25 GiB, automatic idle maintenance enabled after 10 minutes, and diagnostic retention 14 days. Save changes in Storage; they do not alter the worker count. Guarded builds enforce the configured minimum (at least 10 GiB). Cleanup never deletes tracked files, personal checkouts, simulator devices or global Xcode data. Out-of-job maintenance only cleans verified checkouts of persistently disabled, stopped user services, because online listeners can accept jobs during deletion. Online runners clean their own caches in CI when space is low or a cache is over its size limit. The manual button uses the same protections. Expired runner diagnostic files are removed only during safe stopped-service maintenance, preserving the newest Runner and Worker log of each kind. Automatic maintenance checks approximately every 30 minutes after the idle threshold. No service is automatically stopped or started for cleanup.

Every manageable local project has Start and Stop buttons. Start All / Stop All operate on every manageable local user LaunchAgent, regardless of table filters; active jobs and unverified running states are skipped. Stop disables the service across login and unloads it, while Start re-enables and loads it. The monitor itself remains running. GitHub runner registration and credentials are preserved. Stop and restart recheck GitHub and local process activity immediately before the operation; GitHub could still assign a job between the last check and launchctl, so avoid stopping while new jobs are being dispatched. Remote/system services are not managed. If the monitor restarts while a browser tab is open, an explicitly rejected management request renews its localhost-only session and retries once. Transport failures are never automatically replayed because the original action may have executed. Service controls request fresh local and GitHub status immediately; the dashboard refreshes after the request even when automatic refresh is paused. LAN viewing remains read-only.



## View the dashboard on your local network

By default the service remains bound to localhost. Enable optional read-only LAN viewing:

```bash
bash install.sh --lan
```

From another device on your trusted private IPv4 network, open `http://<Mac-LAN-IP>:8768/` or the Mac's Bonjour hostname (for example, `http://emm5pro.local:8768/`). Allow incoming connections in the macOS firewall if needed. The listener accepts private IPv4 clients and only expected destination-IP/hostname Host headers. Runner and storage management, bulk controls and CPU-worker changes remain restricted to the existing localhost interface and control token. The separate summary port stays on loopback.

LAN viewing is unencrypted and unauthenticated; private repository names, job history and resource information are visible to permitted network clients. Use only on trusted networks. Do not forward this port on your router or expose it via a public reverse proxy. Private VPN networks may also be reachable. Disable LAN viewing with `bash install.sh --no-lan`.



## Queue management

Open the Queue tab on localhost with GitHub integration and management enabled. It displays queued, pending and requested workflow runs, plus in-progress runs. Clear All Queues and Clear Project Queue request cancellation only for pending statuses after a fresh GitHub status check. Cancellation is not atomic with the status check; a run can start during that interval. Individual active-run cancellation requires separate confirmation and affects the entire workflow, not just a runner's job. Bulk cancellation enumerates pending run IDs (up to 1,000 per status), reports requested/skipped/failed counts, and never force-cancels workflows. The authenticated GitHub CLI needs permission to write Actions in the affected repositories.

The always-visible **Guarded builds** control below the dashboard header shows the current pause state, including changes made in Terminal. Use **Pause guarded builds** or **Resume guarded builds** without opening the Queue tab. Both controls share the same policy. LAN viewers see the state but cannot change it. Pause refresh is a separate browser-only control. Pause Guarded Builds persists a marker at `~/.local/share/ci-host-locks/pause-builds`. Updated CI guards wait before acquiring the build slot; the current guarded build continues. Resume removes the marker. This is a cooperative pause, not a GitHub scheduling suspension: GitHub may assign jobs and unguarded setup/quick checks can still run. Job timeouts continue counting, so resume before those expire. All participating workflows must use the updated guard. Queue management is localhost-only; LAN viewers can inspect queues but cannot change them.


On phones, Completed jobs uses compact vertical cards instead of a horizontally scrolling table. Each card shows project, result, job, completion time, duration and runner. The first 20 entries are shown with a Show more jobs button for the remaining history; desktop retains the full table.

### On-demand runner management (macOS)

Open **Automation** on the localhost dashboard after upgrading. Automation is
off by default, and every runner initially remains in Manual mode. Set the desired
modes individually or apply On Demand to all eligible runners, then enable and
save automatic settings. Only repository-scoped current-user LaunchAgents
are eligible. Remote/system runners stay read-only. Existing registrations,
workflow YAML, workspaces, CI job names, shared build lock, and N−1 worker policy
are unchanged.

- **On Demand:** start for a queued job whose labels match the registered runner.
  Polling includes jobs within already-running workflows. Stop after five minutes
  of confirmed idle state and no pending or active workflows, by default.
- **Always On:** automatically restart a stopped service, subject to admission
  limits. **Manual:** no automatic start/stop. **Disabled:** no automatic wake-up;
  an already running service stops only after safe idle checks; use manual Stop
  if immediate shutdown is desired.
- Defaults: 60-second minimum start-to-start poll interval, five-minute cooldown, two
  running local services maximum for auto-start, 8 GiB estimated memory headroom,
  pressure checks enabled, and no new automatic starts during guarded-build pause
  or serious/critical thermal pressure. The cap includes manually running services
  and unknown states; manual Start/Start All can exceed it. All builds still use
  their existing guard policy. Starts are prioritized by oldest matching queued
  job, and at most one automatic service starts per poll.
- Manual Stop changes managed runners to Disabled after a successful request;
  manual Start from Disabled changes it to Manual, or holds an On Demand runner
  awake for one hour. Manual Restart also holds an On Demand runner awake.
- GitHub API rate limits trigger backoff; independent repository scopes are scanned concurrently (up to four at once), and the start-to-start interval is lengthened dynamically to reserve
  part of the request allowance. Truncated job/run lists, unverified registration,
  missing telemetry or API failures defer automatic actions. Huge queues may need
  manual Start. API permissions must include reading Actions jobs and runner details.
- A registration heartbeat is attempted after seven days without confirmed GitHub
  connectivity for On Demand runners (including initial unknown age). It respects
  resource admission; long-term unavailable or Disabled runners can still expire
  after 14 days. Existing expired registrations require repair; the monitor does
  not silently re-register runners or manage credentials.
- Persistent runners have a small unavoidable race between idle checks and GitHub
  assigning a job. The monitor rechecks the workflow queue, runner and local worker
  before shutdown, serializes management with cache cleanup, and never intentionally
  interrupts an active job. GitHub recommends ephemeral runners for fully
  race-resistant autoscaling. Jobs may wait during Mac sleep, logout, disconnection,
  resource limits or API backoff. A queued self-hosted job times out after 24 hours.
- The Automation tab reports per-runner reason, sleeping/listening/active counts,
  current RSS and last observed idle RSS for sleeping runners (not a guarantee of
  reclaimed physical memory), and the latest automatic action history. Policies,
  manual holds, observed connectivity and a bounded history survive monitor
  restart in the monitor state directory's `auto-runners.json`. A new idle
  cooldown begins after restart. LAN access remains read-only.

**Sleep / Sleep all:** available when automatic management is enabled. Sleep
changes the selected eligible runner (or all eligible local runners) to On
Demand, clears a manual-start hold, and requests shutdown at the next safe
scheduler check without waiting out the normal idle cooldown. Running jobs
and pending or active workflows are protected; the request waits for confirmed
local/GitHub idle state and an empty workflow queue. Pending sleep requests
survive a monitor restart, and are cleared when the runner is confirmed
offline or when a manual Start/Stop/Restart or explicit mode change overrides
them. The runner can wake again for matching jobs. Sleep all includes stopped
or disabled eligible runners (returning them to On Demand); it does not affect
remote/system runners. Unlike Stop/Stop all, Sleep does not disable future
automatic wake-up. The controls remain read-only over LAN.

A verified local shutdown requested by automation is displayed as **Sleeping** even while GitHub still reports Idle; the GitHub column continues to show the actual last reported status. A running or busy runner is never labelled Sleeping.
