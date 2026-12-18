# Getting around

![Login](img/login.png)

**Logging in.** The dashboard runs on port 5000. Log in with your email address and your password;
a new account chooses its password through the invitation mail (the initial administrator logs in
with its username); if your account has two-factor authentication, the one-time code is
asked next. On the first login everyone sees a one-time notice that this is community-supported
software and where to report issues.

**The top bar.** From left to right: the wordmark, the **cluster switcher**, the module tabs, and on
the right the connection state, **Refresh**, the updater's state for administrators, the language,
the light/dark switch and your user menu. Click the wordmark to go back to the overview.

**The overview.** HyperCore Manager opens on the overview: every cluster you can see, under its MSP,
its customer and its folder, each with the same facts as in the cluster list (alert badges, when it was
last seen, dry run or live, health score). Small customers and folders sit next to each other; a folder
with many clusters takes the full width. Each card also shows the cluster's storage use as a gauge (green, amber
from 70%, red from 85%; hover for the amounts; the same figure as the storage chart under Nodes & Drives) and its
running VMs out of all its VMs (▶ 11/16). Both are up to a minute old, and show only for clusters you see whole,
not for a cluster where you see just some of its VMs. Use it to see all your customers' clusters on one screen. It
shows the folders to everyone, including users whose cluster list shows their clusters without folders. The
search box filters it the same way the cluster list's search does. Click an MSP, customer or folder to fold
it away; your browser remembers that, apart from what you fold in the cluster list, and a search shows everything
again. Click a cluster to open it on its VM
list. The wordmark and **Overview** at the top of the cluster list bring you back here. If you can see only
one cluster, HyperCore Manager opens that cluster instead.

**The cluster switcher.** The button shows the selected cluster, the folder it is in, and badges for
alerts on your *other* clusters, so a problem elsewhere stays visible. Click it for the cluster list:
**Overview** at the top, then folders and the clusters in them, with a search box that matches folder names, cluster names and
addresses. Folders and the MSP / customer headers above them collapse with a click; folders carry a colour. Under each cluster you see when it was last seen,
whether its balancer runs in dry-run or live, and its health score once Foresight has one. Click a
cluster to select it; every tab then shows that cluster. Folders sit in the tenant tree (MSP ›
customer › folder, Settings → Access → Tenants); whoever may manage them there creates folders with
**+ New folder** at the bottom of the list and moves clusters between them from the folder menu (the
"⋯" button). You see only the folders and clusters your roles reach.

**Alert badges.** Next to a cluster's name in the cluster list, coloured badges count what is wrong on it right now,
in the order and colours of HyperCore's own cluster header: red ✕ critical, orange ⚠ warning,
yellow ? notice, blue i info. Only badges with a count show. They carry the cluster's active
HyperCore conditions (a failed drive, a node low on memory; HyperCore's own descriptions, in
English), a cluster update that HyperCore terminated, and VM consoles left logged in (see
Settings → Console). Click a badge for the list: node, description and since when, per line.
**Mute for N days** hides one line for everybody until then (who muted it is shown in the
collapsed *Muted* group); if it comes back after the mute ran out, it shows again. **History**
lists past conditions with their start, end and duration, filtered by severity and period.
The badges are an overview, up to five minutes behind the cluster, not an alarm: HyperCore's
own e-mail and syslog alerts stay the place for that.

**The tabs.** In the top bar: Infraviewer, Clusterbalancer, Foresight, Backup, Vulnerabilities and Settings
(Vulnerabilities for whoever may see findings, Settings for whoever holds a permission behind one of its panels), each with its own sub-tabs below the
breadcrumb. The user menu (your initials, far right) holds Modules for administrators of the whole
installation, Account, the Manual and Sign out. The language selector offers English, Dutch, French
and German.

**Back and Forward.** The browser's Back button returns to the previous tab, sub-tab, cluster or VM page
you opened in HyperCore Manager, and Forward goes the other way; only from the first page you opened
does Back leave HyperCore Manager. While a dialog is open, Back does nothing: close the dialog first.

**Light and dark.** The dashboard follows your computer's light or dark setting. **☾ Dark** /
**☀ Light** in the top bar overrides that for this browser; the login page, the console and the
manual follow the same choice.

**Reading the screens.** Every chart is live and refreshes on its own every 30 seconds; the
time range selectors on a tab apply to that tab. A grey badge or a dash means no data yet: a
cluster registered minutes ago has no history, and Foresight needs 14 days before its forecasts
are reliable. The footer bar says how far that collection has come.

**What changes the cluster.** Most of the dashboard only reads. What writes is marked and needs its
own permission: the Clusterbalancer, once switched out of dry-run, live-migrates VMs; a VM's **Edit**,
power actions, snapshots, clones and **New VM** (Infraviewer); a **Console** session; backups (a snapshot
per run) and restores (a new VM); test restores, which create a temporary VM, start it and delete it
again; and deploying or removing a backup proxy VM. Changes that need the VM off ask first and can be
scheduled; deletions ask for the name.

**Setting up a new installation?** [Getting started](01a-getting-started.md) walks through the tenant
tree, the first cluster and the first users, step by step.
