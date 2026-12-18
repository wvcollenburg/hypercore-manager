# Integrations: the public API

HyperCore Manager can hand what it knows to other tools: a monitoring system (Zabbix, PRTG,
Prometheus and Grafana), a SIEM (Microsoft Sentinel, Splunk, QRadar), a ticketing system
(TOPdesk, ServiceNow, Jira Service Management) or a CMDB. That covers cluster health, VMs, alerts,
backups, vulnerabilities, capacity forecasts and replication. Two ways:

- **Pull:** the tool calls the **public API** at `/public-api/v1` with a token. Read only.
- **Push:** HCM sends every new event to a **webhook** or a **syslog server** as it happens.

Both are off until an administrator switches the public API on.

## Switching the API on

**Settings → Access → API clients**, then **Public API on**. Only someone with the right to manage
the installation at the root can switch it. While it is off, every `/public-api/` address answers
`404`, as if it did not exist, and nothing is pushed.

## API clients

Every tool that calls the API gets its own **API client**, with its own token. Don't share one
token between two integrations: when one is decommissioned or leaks, you revoke just that one.

**New API client** asks for:

| Field | What it does |
|---|---|
| Name | How you recognise it, for example *Zabbix NOC*. |
| Place | What the client sees: the whole installation, an MSP, a customer, a folder or one cluster, with everything below it. Something outside its place answers `404`, so a token cannot find out what else exists. |
| Role | What it may read there. The built-in **API reader** role reads clusters, VMs, backups and vulnerabilities. A client's role must be read-only. You can only give what you hold yourself at that place. |
| Contact address | Who gets the warnings about this client (unused, expiring, heavy use). HCM mails a link to confirm it first. The person who created the client gets a copy. |
| Lifetime (days) | Default 365. There is no maximum, but more than 730 days (two years) is outside good practice, and HCM asks you to confirm it. |
| Allowed source addresses | Optional. IP addresses or ranges (CIDR) the token works from; from anywhere else it answers `403`. |
| Per-VM vulnerability events | *Critical only* (default) or *critical and high*: whether this client also gets `vuln.high_open` events. |
| Log every call | Off: calls are counted per hour. On: every call is kept for 90 days (time, path, status, address). |

**The token is shown once**, when you create the client. HCM keeps only a hash of it. Copy it straight
into the tool. Lost it? Click **New token**: the old one stops working at once.

### What happens to a client over time

- **14 days without a call:** a warning mail to the contact address.
- **90 days without a call:** the client is disabled. Time while the public API was switched off does
  not count.
- **14 days before it expires:** a warning mail. On the expiry date the client is disabled.
- **Enable with a new token** brings a disabled client back, always with a new token; the old one never
  works again.
- **Revoke** disables it at once. **Delete** removes it and its usage history.

### Limits and heavy use

A client may make **600 calls a minute**. Above that it gets `429 Too Many Requests` with a
`Retry-After` header. Every answer carries `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset`.

A minute above 450 calls counts as heavy. When that happens in three different hours within a week,
the client is flagged and its contact is mailed. If the use is expected (a large CMDB sync, say),
**Approve heavy use** with the peak you expect and a reason. The warnings then stop until the use
goes 25 % above that level.

Thirty wrong tokens from one address within 15 minutes block wrong tokens from that address for
15 minutes; a valid token from the same address keeps working, and a request without any token is
not counted. Wrong tokens don't count against signing in to the dashboard, so a misconfigured tool in
an office doesn't lock that office's people out.

Behind a reverse proxy, set `HCM_TRUSTED_PROXIES` (see [Installing and updating](08-installing-and-updating.md)).
Otherwise every caller seems to come from the proxy's address: the limit then counts all callers
together, and a client's address allowlist only ever sees the proxy.

## Using the API

```
curl -H "Authorization: Bearer hcm_3f9a1c0b7e2d_…" https://hcm.example.com/public-api/v1/status
```

- **The specification** is at `/public-api/v1/openapi.json` (OpenAPI 3.1), readable without a token.
  Tools such as Postman import it directly.
- **API documentation** (the button on the API clients page, `/api-docs`) shows every call and field,
  with examples, and lets you try them with a token.
- **Only the token signs in.** The dashboard's own sign-in does not work on the public API, and a
  token does not work on the dashboard.
- **Times** are UTC (`2026-12-18T09:14:03Z`). **Units** are bytes, seconds, counts and ratios from 0
  to 1 (CPU 0.31 means 31 %).
- **Lists** come in pages: `items`, `next_cursor` and `as_of`. Pass `next_cursor` back as `cursor` for
  the next page; it is `null` on the last one. `limit` is at most 1000.
- **Filters:** `cluster`, `folder` (covers everything below it), `vm`, `severity` and more per call.
  Repeat one for "or": `?cluster=a&cluster=b`.
- **Errors** are RFC 9457 problem details:
  `{"type": "about:blank", "title": "Not found", "status": 404, "detail": "…", "instance": "/public-api/v1/…"}`.
- **New fields can appear** in later versions. Ignore fields you don't know, and treat an unknown
  value (a new event type, say) as "other".
- **Never in an answer:** passwords, keys, tokens, notes on findings, who muted something, and the
  address HCM uses to reach a cluster. Node LAN addresses are included.

### What you can read

| Call | What it answers |
|---|---|
| `GET /status` | HCM's version, which modules run, per cluster whether its data is fresh, and this token's expiry. A good health check. |
| `GET /folders` | The MSPs, customers and folders the client sees. |
| `GET /clusters`, `/clusters/{id}` | Per cluster: state (ok, warning, critical, unreachable), nodes, VMs, capacity, open alerts. |
| `GET /clusters/{id}/nodes` | Per node: online, maintenance, witness, CPU and memory. |
| `GET /vms`, `/clusters/{id}/vms/{vm}` | Per VM: state, node, tags, size, disks, NICs with VLAN and IPv4 addresses, current load, protected by backup, open vulnerabilities. |
| `GET /clusters/{id}/vms/{vm}/metrics` | History of CPU, network and disk IO, up to 31 days per call. |
| `GET /alerts` | What is wrong right now: HyperCore conditions, backup notices, open console sessions. Muted alerts are left out unless `include_muted=true`. |
| `GET /backups/status` | Per VM: protected, last success, whether it is late, restore points, last verification and test restore. |
| `GET /backups/runs` | Finished backup runs, oldest first, to poll with `since`. |
| `GET /vulnerabilities/summary` | Per VM: open findings by severity (muted ones not counted), operating systems and their support status. |
| `GET /vulnerabilities/findings` | Findings in the order they changed, to keep a copy up to date with `since`. |
| `GET /capacity` | Foresight's forecasts of when CPU, memory, storage or network runs out. |
| `GET /replication` | HyperCore replication per VM, and whether it still moves. |
| `GET /events` | The event stream (below). |
| `GET /metrics` | Prometheus metrics (below). |

A **backup is late** two hours after the preferred finish of the first run that was due after its
last success. **Replication is stalled** when data waits to be sent and nothing moved for an hour.
A VM that has nothing to send counts as moving, even when it gets no new replication snapshot.

## Events

An event says that something went wrong, that it was solved, or that something happened once.
Poll `GET /events?since=<next_cursor>` every minute or so: you get what is new since the previous
call, in order, and a new `next_cursor`. Without `since` you get the last 48 hours; `since=start`
gives everything kept (90 days). When your cursor is older than that, the answer says `"gap": true`.

```json
{"event_id": "evt_0000000000004b21", "time": "2026-12-18T02:41:07Z", "type": "backup.failed",
 "state": "open", "severity": "critical", "dedup_key": "backup:2f6a…:8e2b…",
 "cluster_id": "2f6a…", "vm_uuid": "8e2b…", "title": "Backup of app01 failed",
 "detail": "the snapshot could not be exported", "link": "https://hcm.example.com/", "data": {"run_id": 18234}}
```

- `state` is `open` when a problem starts (or gets worse), `resolved` when it is solved, and `none`
  for something that happened once.
- **One problem keeps one `dedup_key`** from open to resolved. Use it as the ticket key: open a ticket
  on `open`, close it on `resolved`.
- `link` points into HCM when the mail settings have an address for links; otherwise it is empty.

| Type | Opens when | Resolves when |
|---|---|---|
| `cluster.unreachable` | HCM has had no data from the cluster for 5 minutes | data again |
| `cluster.node_offline` | a node goes offline | online again |
| `cluster.condition` | HyperCore raises a condition (its `dedup_key` is the alert's `alert_id`) | the condition clears, or is muted |
| `backup.failed` | a VM's newest backup run failed | the next successful run |
| `backup.late` | a backup is late (see above) | the next success |
| `backup.verify_failed` | verification of a backup chain failed | the alert closes |
| `backup.test_restore_failed` | a test restore failed | the alert closes |
| `vuln.kev_found` | a known-exploited vulnerability (CISA KEV) is open on a VM, one event per finding | fixed or muted (`data.resolution`); it opens again when the mute ends |
| `vuln.critical_open` | a VM has open critical findings (one event per VM, not per finding) | none left |
| `vuln.high_open` | the same for high; only for clients set to *critical and high* | none left |
| `vuln.mitigation_failed` | a "mitigated" mute's checks stopped holding | fixed or muted again |
| `vuln.out_of_support` | an operating system on a VM is past its end of support | updated or replaced |
| `replication.stalled` | replication did not move for an hour | it moves again |
| `capacity.exhaustion` | Foresight expects a resource to run out within 180 days | the forecast is gone or further out |
| `access.login_failures` | five or more failed sign-ins (dashboard or API token) from one address within 10 minutes | an hour without failures |
| `access.changed` | something changed in users, groups, roles, assignments, guest access, API clients or push targets; the data holds the action code (for example `role.update`) and the place, never a name or address | — (`state` none) |

Only clients placed on the whole installation get the `access.*` events. Events are recorded while
the public API is switched on; the state-based ones are checked every minute (vulnerabilities and
capacity every five).

## Push: webhooks and syslog

On the same page, under **Push: webhooks and syslog**, **New push target** sends events out as they
happen, so the receiving tool doesn't have to poll. A target is placed like a client, and gets the
events of everything below its place. Untick nothing to get every event, or tick groups (backups,
vulnerabilities and so on), and choose the lowest severity.

A new target starts with the events from that moment on; for the history, use `GET /events?since=start`.
Events go out in order, about 15 seconds after they happen.

**Where a target may send to.** HCM checks the address at every delivery. It never sends to itself
(`localhost`), to a link-local address (such as `169.254.169.254`, the cloud metadata service) or
to a multicast address. A private address (`10.x`, `172.16–31.x`, `192.168.x`, `fd00::/8`) works only
for a target placed on the whole installation, which only an installation administrator can create:
an administrator lower in the tree cannot use HCM to reach the MSP's internal network. A webhook
that answers with a redirect is a failed delivery; HCM does not follow it.

### Webhook

HCM POSTs each event as JSON, the same object `/events` returns, to your address with three headers:

| Header | Content |
|---|---|
| `X-HCM-Event-Id` | the event's id; the same on a retry, so deduplicate on it |
| `X-HCM-Timestamp` | Unix time of this attempt |
| `X-HCM-Signature` | `sha256=` and the HMAC-SHA256 of `<timestamp>.<body>` with the target's secret |

The **secret** is shown once, when you create the target (and with **New secret**). Check every
call. In Python:

```python
import hashlib, hmac, time

def from_hcm(body: bytes, headers, secret: str) -> bool:
    ts = int(headers['X-HCM-Timestamp'])
    if abs(time.time() - ts) > 300:          # older than five minutes: a replay
        return False
    want = 'sha256=' + hmac.new(secret.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, headers['X-HCM-Signature'])
```

Any `2xx` answer counts as delivered. Use `https`: the signature proves the sender, it doesn't hide
the content.

### Syslog

RFC 5424 messages over TCP, with TLS (port 6514) or without (514), octet-counted (RFC 6587).
The facility is local0; the syslog severity follows the event (critical, warning, notice, info). The
message is the event as **JSON**, or a **CEF** record for ArcSight, Microsoft Sentinel's CEF
connector and QRadar:

```
<130>1 2026-12-18T02:41:07Z hcm.example.com hcm - backup.failed - CEF:0|HyperCore Manager|HCM|1.13.0|backup.failed|Backup of app01 failed|10|rt=1797561667000 externalId=evt_0000000000004b21 cs1Label=dedupKey cs1=backup:… cs2Label=state cs2=open …
```

### When delivery fails

A failed event is tried again after 1, 5, 15 and 30 minutes, then every 30 minutes. Later events wait
behind it, so the order holds. After 24 hours HCM gives that event up and goes on with the next one.
The target's page shows the state, the last error and a delivery log (30 days). **Send test**
delivers a test message (type `hcm.test`) at once. **Skip this event** gives up a failing event
straight away.

### Foresight's webhook in `.env`

`SENTINEL_WEBHOOK_URL` in `.env` still sends Foresight's critical capacity alerts in its own format
and with its own signature header (`X-Sentinel-Signature`). It is **deprecated**: make a push target
with the *Capacity (Foresight)* group instead, which also resolves the event when the forecast goes
away. Then empty `SENTINEL_WEBHOOK_URL`. A later release will remove it.

## Prometheus

`GET /public-api/v1/metrics` answers in the Prometheus text format: clusters up, nodes up, open
alerts per severity, storage, per VM running, CPU, IOPS, memory, vCPUs and disk size, protected,
last successful backup and late, open findings per severity, known-exploited findings, end of
support, Foresight's days until exhaustion, and replication enabled, stalled and last replicated.
Every sample has the labels `cluster` and `cluster_id`; VM samples also `vm` and `vm_uuid`. What a
client sees follows its place and role.

```yaml
scrape_configs:
  - job_name: hcm
    scrape_interval: 60s
    scheme: https
    metrics_path: /public-api/v1/metrics
    authorization:
      credentials: hcm_3f9a1c0b7e2d_…
    static_configs:
      - targets: ['hcm.example.com']
```

Scrape every 60 seconds or slower: the data behind it refreshes about once a minute.

## Recipes

**Zabbix.** An *HTTP agent* item on `/public-api/v1/metrics` with the header
`Authorization: Bearer …`, then dependent items with the preprocessing step *Prometheus pattern*,
for example `hcm_backup_late{vm="app01"}`. For a quick health item, `/status` with a JSONPath step.

**PRTG.** A *REST Custom* sensor on `/public-api/v1/clusters` or `/backups/status?late=true`, with
the token in the request header and a JSONPath for the channels.

**Microsoft Sentinel, Splunk, QRadar.** A syslog push target in CEF (Sentinel's CEF connector,
QRadar) or JSON (Splunk), placed on the whole installation to include sign-in events. Without a
syslog collector: poll `/events?since=…` from a function or script.

**TOPdesk, ServiceNow, Jira Service Management.** A webhook push target with the backup,
vulnerability and cluster groups, at *warning* and up. The receiving flow (the ITSM's own inbound
webhook or an integration platform) opens an incident on `open` with `dedup_key` as its external
reference, and closes it on `resolved` with the same key.

**CMDB.** Once a night, `GET /vms` (all pages) for name, tags, size, NICs and protection, and
`GET /vulnerabilities/summary` for the operating systems and their support status.

**Grafana.** Prometheus as above, or Grafana's JSON API data source on the public API directly.

## Good practice

- One client per integration, placed as low in the tree as it can be, with the **API reader** role
  or less.
- Set **Allowed source addresses** whenever the tool calls from a fixed address.
- Keep the lifetime at a year or less, and renew the token (**New token**) when it is due.
- Use a team address as the contact, not one person's, so the warnings don't get lost.
- Prefer push for tickets and the SIEM, and pull for monitoring and the CMDB.
- Every change to clients and push targets is in **Settings → Access → Audit**.
