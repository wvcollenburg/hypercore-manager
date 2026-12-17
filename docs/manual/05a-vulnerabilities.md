# Vulnerabilities

The Vulnerabilities tab shows which VMs miss security fixes, which run an operating system that is
out of support, and which have outdated programs installed. Nothing is installed in the VMs: the
backup proxy reads what is installed from the VM's disks while they are not running (from the clones
a backup run already makes, or from a short-lived scan snapshot), and HyperCore Manager compares that
list with public vulnerability data. A VM needs no agent, no login and no network access for this.

Findings are a map of what is vulnerable where, so only **Admin** and **Engineer** see them by default.
App Manager, Backup Manager and Viewer do not, unless a custom role adds the *Vulnerabilities*
permissions (Settings → Access → Roles).

## Switching it on

Scanning is set per folder and is off until someone switches it on. **Scan settings** (on the tab,
for whoever holds *Manage vulnerability scanning* on the folder's clusters) opens the folder's settings:

- **Scan the VMs of this folder** switches it on. From then on, every backup run of a VM in the folder
  also reads what is installed, from the clones the run already has: this takes seconds and needs no
  extra snapshot.
- **Scan snapshot when the newest read is older than (days)**: a VM that is not backed up through a proxy,
  or not recently enough, gets a short-lived scan snapshot instead. The proxy clones it, reads it and
  deletes both. 0 means never: VMs are read during backups only.
- **Scan snapshots from … until …**: the hours in which scan snapshots may be taken.
- **Time limit per VM** (60 to 900 seconds): a read that takes longer is stopped and the VM is listed
  as not scanned.

Scanning needs a backup proxy on the cluster (see the [administration guide](../administration.md)).
**Scan now** on a VM (same permission) reads it straight away, outside the scan hours, also when
scanning is off for its folder or no backup covers it. It is on the VM's page and on each line under
**Not scanned**. To scan a VM that has never been scanned, use **Scan a VM…** at the top of the tab: it
lists the cluster's VMs you may scan, with a filter on the name; **Scan now** reads the one you pick and
**Open** shows its page (for a VM without results: *not scanned yet*, with the last attempt and its
reason). The button shows *Scanning…* until the read is done and the page then refreshes itself. A proxy
reads one VM at a time, so while it is busy a scan is refused; try again a little later. Proxy VMs are
never scanned and are not listed.

## Encrypted VMs: unlock keys

A VM whose disks are encrypted with BitLocker or LUKS can only be read with its key. Without one it is
listed under **Not scanned**, and for BitLocker the line names the **key ID** the volume needs, the same
ID that `manage-bde -protectors -get C:`, Active Directory and Entra list the recovery key under.

**Unlock keys** (on the tab, for whoever holds *Manage unlock keys*, by default Admin only) stores keys
for the scan:

- **Where they are kept.** On the cluster's **proxy VMs**, encrypted, never in HyperCore Manager.
  HyperCore Manager passes a key on when you add it and keeps no copy. The proxy inside HyperCore
  Manager itself never stores keys, so a cluster needs a proxy VM (0.8.0 or later) for this; the
  dialog says when there is none.
- **Write-only.** Keys can be added, replaced and deleted, never read back, not even by an
  administrator. The list shows the key ID (BitLocker) or the VM (LUKS), the last group of a recovery
  password, when it was added and last used, and on which proxy it is missing.
- **Scan only.** Only the vulnerability scan uses stored keys, and a disk opened with one gives the
  list of installed software, nothing else: its files cannot be listed or downloaded. Restoring files
  from an encrypted VM still asks for the key, as before.
- **BitLocker keys are found by their key ID**, so they need no VM: a renamed VM, or one restored on
  another cluster, still finds its key. A **LUKS** passphrase belongs to one VM; a VM can have several,
  they are tried in turn.

**Add key** takes one key: a BitLocker recovery password with its key ID (the *Add key* button next to
a not-scanned VM fills in the ID), or a LUKS passphrase for a VM. **Import CSV** takes many at once, for
example a spreadsheet of recovery keys or an Active Directory export:

| Columns | For |
|---|---|
| `ID` and `Password` (also accepted: `Key ID`, `Recovery password`, `msFVE-RecoveryGuid`, ...) | BitLocker |
| `VM` (name or UUID) and `Passphrase` | LUKS |
| `Comment` (optional) | either |

The file is checked first: the report lists per line whether a key is new, replaces a stored one, is
already there, is invalid (a recovery password is 8 groups of 6 digits, each a multiple of 11) or
appears twice, with the line number and key ID only, never the key. Nothing is stored until you
confirm. A replaced or added proxy VM starts with an empty store: add or import the keys again.

After adding a key, **Scan now** on the VM reads it at once; otherwise the next scan does. A VM that was
found locked waits for a proxy that holds keys: its backups then skip the read.

## Where the data comes from

| Source | What it tells |
|---|---|
| Linux distribution trackers (Debian, Ubuntu, Red Hat and derivatives, SUSE, Alpine, via Grype) | which installed package versions have a known CVE, and in which version the distribution fixed it |
| Microsoft (Security Update Guide) | which CVEs the installed Windows build and .NET Framework still miss, and the update that fixes them |
| CISA KEV | which CVEs are known to be exploited; Microsoft's own "exploited" flag counts too |
| EPSS | the chance a CVE is exploited in the next 30 days |
| endoflife.date | when an operating system version stops getting security fixes |
| winget | the newest version of third-party Windows programs |

The data is downloaded by the scanner service on the HyperCore Manager host and refreshed daily
(the known-exploited list twice a day, end-of-support dates weekly); the badges at the top of the tab show each source's age. Every VM is checked again when
its inventory changes or the data is newer, at least once a day. **Refresh data now** (administrators
of the whole installation) fetches all sources at once; it takes a few minutes.

## The overview


The tiles count the scanned VMs, open findings that are **known exploited**, **critical** and **high**,
the VMs at or near **end of support**, outdated programs, and muted findings (counted apart, never in
the other tiles). The table lists every scanned VM with its operating system and the same counts,
worst first; **Checked** says when it was last compared with the data.

**Not scanned** lists the VMs whose newest read failed, with the reason and a **Scan now** button. They are never left out
silently: a VM that cannot be read is a gap, and the list shows it. When an older read exists, its
results are still shown and marked *older results shown*.

### Check by hand

Some software this scan cannot check: Exchange, Office and SQL Server updates, and every appliance or
program without a source of its own. When such a CVE lands on CISA's known-exploited list, staying silent
would look like "not affected". So the scan compares those entries with what it found installed:

- **Check by hand** (red, above the VM table and on the VM): a known-exploited CVE for something that looks
  installed on these VMs, and why it is thought so: *Notepad++ 7.8.8 installed · outdated*. Nothing tells
  whether the VM has the fix; the vendor's advisory names the update. These count in the new-findings
  mail, even on a VM's first scan.
- **Other known-exploited CVEs this scan cannot check** (collapsed): the rest of the last 90 days, mostly
  appliances (firewalls, VPN and mail gateways). If one of those runs as a VM here, check it by hand.

A program winget knows stays listed for a year while winget calls the installed copy outdated, and goes
as soon as it is current. Everything else stays 90 days from the day it was added to the list, since
nothing shows when it was patched. Matching is on names: it errs towards listing (a look too many) and
never shortens a product to one common word (*Plex Media Server* is not *Windows Media Player*). Phones,
tablets and Macs are left out.

## A VM


Click a VM to see what to do, most urgent first. Findings are grouped by the action that fixes them:

- **End of support** comes first: an operating system that gets no fixes anymore cannot be patched
  out of its findings. *Support ends soon* appears from six months before the date; paid extended
  support (ESU) is mentioned where it exists.
- **Install the latest cumulative update** (Windows): one card for every CVE the installed build
  misses, with the update's KB number and the build it brings.
- **Install the .NET Framework update** (Windows): the same for .NET Framework; see
  [.NET Framework](#net-framework) below.
- **Upgrade a package** (Linux): one card per source package, from the installed version to the one
  that fixes all its CVEs.
- **Remove older kernels** (Linux): only the newest installed kernel is checked. Older kernels are
  listed for removal; make sure the VM actually runs the newest one.
- **Update a program** (Windows): programs older than the newest winget version.

Each card shows the worst severity, the number of CVEs and how many are known exploited; **Show all**
lists the CVEs. A **KEV** or *exploited* mark means: handle this first. *Back again* marks a finding
that was fixed and has returned, for example after a VM was restored from an older backup. A CVE that
is widely known by a name carries it next to its number (*NemesIIS*, *Log4Shell*), and the filter
above the cards finds CVEs by number, name or package.

Below the cards:

- **No fix available yet** is collapsed and not counted: nobody can act on these CVEs yet. They become
  findings as soon as the distribution publishes a fix. Opened, it shows the kernel apart from the other
  packages, each with its numbers per severity. Expect a large kernel number on every Linux VM: since 2024
  the Linux kernel publishes a CVE for almost every bug fix, and distributions assess few of them. It says
  little about the VM; a critical one there is worth a look, not an alarm.
- **Installed programs**, each marked current, outdated or not recognised. Outdated is not the same
  as vulnerable, but for third-party software it is the useful signal. A program winget does not know
  is not guessed at.
- *Restart pending* means Windows has installed updates that wait for a reboot: until then the
  findings they fix are still shown.

### .NET Framework

.NET Framework is checked like Windows itself: the proxy reads the version of its files (the version
Windows shows in the registry does not change with security updates), and the scan compares it with
Microsoft's fixes for that Windows version and .NET line (4.8.1, 4.8, or 4.6.2 to 4.7.2; 3.5 when it is
enabled). Missing fixes are one line under *What to do*: the update to install, with the CVEs it fixes.
On Windows Server 2016 and Windows 10 1607 that update is Windows' own cumulative update, and the line
says so.

A .NET Framework older than 4.6.2 gets no fixes anymore: it shows as a line of its own at the top.
When .NET Framework could not be checked (a VM read by a proxy older than 0.7.1, or a Windows version
Microsoft lists no .NET fixes for), the VM's page says why, and its known-exploited .NET CVEs show under
*Check by hand* instead.

## Notes, acknowledge and mute

Click a CVE to open it: severity, EPSS, installed and fixed version, when it was first and last seen.

**Notes** (*Write notes on findings*; reading other people's notes needs *Read notes on findings*) are for whatever the next person should know. A note is seen by
its author, by people with the same access level and by people higher up in the tenant tree, never by
people lower down: an MSP engineer's note is not shown to the customer's own staff. Only the author
edits or deletes a note.

**Acknowledge** (*Acknowledge findings*) means seen and being handled, optionally with a planned fix
date (marked overdue once it has passed). The finding stays counted; everyone who sees it sees who acknowledged it.

**Mute** (*Mute findings*) takes a finding out of the counts and the mails. A mute always needs:

- a **reason**: managed by the appliance's vendor, not exploitable here or mitigated, risk accepted,
  or false positive;
- a **duration** of 1 to 365 days (90 by default); and
- a **scope**: this VM, every VM with one of its HyperCore tags on this cluster (an appliance type
  running on many VMs), every VM of the cluster, or every VM of the folder. A wider scope needs the
  permission on that whole scope; for a tag, the permission on the cluster or on that tag (access to
  one VM with the tag is not enough). Tags are those HyperCore had when the VM was last scanned.

A mute is never private: everyone who sees the finding sees the mute, by whom, why and until when.
It ends by itself when its days are over, and earlier when the CVE is added to the known-exploited
list or its severity rises; the person who set it gets a mail. **Unmute** and **Withdraw** are for
the author and for people at the same level or higher up: a mute set at the MSP cannot be lifted by
the customer. Every mute, unmute and acknowledgement is written to the access audit.

### Verified mitigations

A mute with the reason *not exploitable here, or mitigated*, on one VM, can carry up to five
**checks** that HyperCore Manager verifies at every scan, against what is saved on the VM's disks:

| Check | Windows | Linux |
|---|---|---|
| Service disabled | the service's start type is *Disabled* (use the service name, `Spooler`, not the display name) | the unit is masked, or not enabled |
| Firewall rule present and enabled | a rule with that name or ID, enabled (local or from a group policy, once applied) | a saved firewall configuration (nftables, iptables, firewalld, ufw) contains the text |
| Package or program not installed | no installed program's name contains the text | no package with that name |
| Registry value (HKLM) | a value under `HKLM\SOFTWARE` or `HKLM\SYSTEM` equals what you expect, or is absent | – |
| Line in a configuration file | – | a line in the file is present, or absent |

Registry values and configuration lines are not part of what a scan collects. The proxy checks them
while it reads the disks and answers only *holds*, *does not hold* or *cannot tell*; the value itself
never leaves it. They need proxy 0.8.0 or later: with an older proxy they stay *not verified yet*.

- **Registry value**: give the key (`HKLM\SYSTEM\CurrentControlSet\Services\Spooler`), the value
  name (`Start`) and the expected value (`4`); numbers are compared as numbers, so `4` and `0x4` both
  match. `CurrentControlSet` is the control set Windows starts with.
- **Configuration line**: give the absolute path (`/etc/ssh/sshd_config`) and the line
  (`PermitRootLogin no`). Comment lines do not count; spaces and upper/lower case do not matter. The
  file name may hold `*` (`/etc/ssh/sshd_config.d/*.conf`): *present* then means in one of the files,
  *absent* in none of them. A file that does not exist gives *cannot tell*.
- Refused, both when you save and again on the proxy: password files, keys and certificates
  (`/etc/shadow`, `.ssh`, `*.key`, `*.pem`, ...), and registry values whose name suggests a secret
  (`Password`, `Secret`, `Credential`, Winlogon's `Default...`).

The finding shows *verified* while every check holds. When one no longer holds in a read made after
the mute was set (a service set back to automatic, a rule removed, a program installed again, often by
an update or a group policy), the mute ends, the finding counts again, and the person who set it and
the folder's closest administrator get a mail. A read from before the mute never lifts it: the mute
shows *not verified yet* until the next read.

What a scan cannot see: a service that is only stopped (it starts again at the next reboot: disable
it), firewall rules that were never saved, and whether a rule actually blocks the traffic (rule order,
profiles). A mitigation outside the VM
(a network firewall) is muted with the same reason, without checks.

## Mails

Mails carry counts and a link to the tab, never the findings themselves: a list of what is vulnerable
where does not belong in a mailbox.

- **New urgent findings**: per folder, to its closest administrator, when VMs got new critical or
  known-exploited findings. A VM's first scan sends none; everything is new then.
- **A mute ended early** (the CVE became known exploited, or its severity rose): to whoever set it.
- **A mitigation no longer holds**: to whoever set the mute and to the folder's closest administrator.
- **Mutes ending within a week**: a reminder to whoever set them.

Mail must be configured (Settings → Mail); the recipients are the same as for verification mails.

## Coverage and limits

What is covered: Linux packages from the distribution's own tracker, Windows and its cumulative
updates, .NET Framework, end of support for both, and installed Windows programs (outdated or current).

What is not covered, or not yet:

- **Software bundled inside applications** (a Java runtime shipped with an application, a library
  inside a program's folder), language packages (pip, npm, jar files) and container images inside VMs.
- **Programs without an installer entry**, and Microsoft Office and SQL Server updates (their
  known-exploited CVEs do show, under *Check by hand*). Modern .NET (5 and later) installed with Windows
  programs is covered only as far as winget knows it.
- **Installed is not running.** The disks are read while the VM is not running: a service that is
  stopped but not disabled, or a newer kernel the VM has not booted yet, is not seen as such.
- **Encrypted volumes** (BitLocker, LUKS) are read only with a stored key (see
  [Encrypted VMs](#encrypted-vms-unlock-keys)); without one such VMs show as *partly read* or not
  scanned. Keys are not yet fetched from Active Directory or Entra by themselves: export and import them.
- **Freshness**: results are as old as the read they come from (the last backup or scan snapshot);
  the VM's page shows when that was.
- Appliances and operating systems the trackers do not know (for example firewalls with their own
  firmware) get no package findings; they may still get an end-of-support date.
