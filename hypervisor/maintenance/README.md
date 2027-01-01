# Weekly update window

Updates Walter, its containers and this machine once a week, with a full backup before, tests after, and a rollback
that needs nobody. Starts Tuesday at 04:00 local time.

```mermaid
flowchart TD
  T["Timer: Tuesday 04:00"] --> C["Full copy of Walter's system disk"]
  C -->|"no proof of a new copy"| A
  C --> G["On Walter: idle? healthy?<br/>new backup made, and does it restore?"]
  G -->|"in use"| D["Put off until tomorrow,<br/>until Friday"]
  G -->|"a check fails"| A["Alert. Nothing was changed"]
  G --> I["Container images, one at a time"]
  I -->|"a test fails"| IR["Old image and its data come back"] --> P
  I --> P["Ubuntu packages, NVIDIA driver, kernel"]
  P --> R["Reboot Walter if needed and idle"]
  R --> X{"Same tests again"}
  X -->|"fail"| XR["Old packages come back,<br/>second reboot"] --> B["Alert"]
  X -->|"pass"| K["Keep only the newest full copy.<br/>Pull request for image pins"]
  K --> H["This machine's packages (host-patch)"]
  H --> N["Reboot needed? A daily reminder.<br/>It never reboots by itself"]
```

Walter's side, the tests and the rules for each image: [walter/maintenance](../../walter/maintenance/README.md.tmpl).

## Install

Needs `host-backup` and `host-patch` in `/usr/local/sbin` (the owner's tools, not in this repo), `git`, `gh` (signed
in), `notify-send`, and `~/.config/deck/site.env` with `BACKEND_SSH_USER`, `BACKEND_LAN_IP` and `WALTER_DOMAIN`.
Deploy Walter first: its part must exist.

```bash
hypervisor/maintenance/maintenance-setup.sh                 # the plan; changes nothing
sudo hypervisor/maintenance/maintenance-setup.sh --apply
sudo hypervisor/maintenance/maintenance-setup.sh --remove   # undo
```

It turns off `host-backup-walter.timer`, because the window makes that copy itself, right before the update. The
nightly `host-backup-config.timer` stays. Run `--apply` again after a change to these files: root runs its own copies.

## Use

```bash
spark-window status              # last run, open alerts, reboot needed?
sudo spark-window run --now      # don't wait for Tuesday
sudo spark-window ack            # clear the alerts
journalctl -u spark-window
```

**Alerts** are desktop notifications. They come back every day at 10:00 and after each login until `ack`. Nothing is
sent to a phone or by email.

**Your part each week:** merge the pull request if you want LiteLLM, Open WebUI or Pocket-ID updated (merging is the
approval; the next window installs it), and reboot this machine when the reminder asks: `sudo host-patch reboot`, then
`sudo host-patch verify`.

## Good to know

- **Game mode or host mode puts the window off**, as does a chat in progress. If that is still so on Friday, you get an
  alert: no updates that week.
- **Exit codes are not trusted.** `host-backup` exits 0 when it skips, so the window checks its record of the last
  completed copy. Without a new one nothing is updated.
- **The pull request is opened with your GitHub account** (`gh`), one at a time, on a branch `auto/image-updates-…`. If
  the keyring is locked at 04:00, you get an alert; the updates on Walter are not affected.
- **A failure on Walter** stops the window before this machine is touched, and no older copy is removed.
- The machine must be on at 04:00. A missed night is not made up during the day; the next one until Friday is used.
- The edge host is not part of this: Ubuntu's unattended upgrades cover it (`spark-edge-check` reports).
