# Per-host FC/storage monitoring — investigation status

Status: **investigation; no FC check is implemented.** This page records what the current collector reads, what public Morpheus sources document, and how to collect the missing evidence safely. It contains no customer topology.

## Coverage gap

`Morpheus Datastore <name> Multipath` evaluates datastore-level counters from the datastore `config` (`multipathPaths`, `multipathActive`, `multipathFailed`, `multipathState`). It does not evaluate FC port state, HBA identity, per-host LUN paths, a per-host expected-path baseline or per-host mount state. A degraded port or path on one host can therefore be visible in the Morpheus UI while the datastore service is OK.

Current behaviour, traced in the 1.3.0 candidate:

- `normalize_hypervisor()` keeps power/status, maintenance, membership, CPU/RAM stats and the hardware sensor summary. The `interfaces`, `controllers` and `config` arrays of `/api/servers/{id}` are discarded.
- `normalize_datastore()` keeps the four multipath values and `locations[]` (`refType`, `refId`, `status`, `statusMessage`). Cluster datastore listings are preferred over cloud listings.
- Datastore freshness uses the cluster or cloud `lastSync` (`sync_timestamp`). This is an inventory synchronization time, not a path measurement time.
- `check_multipath()` is CRIT for an offline datastore, an explicit failed state or zero active paths; WARN for failed paths, active below reported total or below `min_paths` (default 2); UNKNOWN for missing/inconsistent counters. There is no independent expected total, so a simultaneous drop of total and active paths is not detected.

## Public sources reviewed (2026-12-09)

| Source | Finding |
| --- | --- |
| [HPE Morpheus OpenAPI](https://github.com/HewlettPackard/morpheus-openapi) `dev-9.1` (`d2d23aa`), `dev-9.2` (`0f45fa5`), `dev-9.3` (`651d349`) | No documented endpoint for FC port, HBA, per-host LUN path or multipath state. FC-related fields are limited to `fiberWwn` and `wwn` on storage volumes. `GET /api/servers/{id}/devices` documents PCI/USB passthrough devices (bus/slot/vendor/status `ATTACHED`), not port or path operational state. Host-profile `multipath` is desired configuration (`findMultipaths`), not runtime state. |
| [HVM storage operations 9.1](https://docs.morpheusdata.com/en/9.1/infrastructure/clusters/hvm/storage_operations.html) | FC is a transport for HPE clustered datastores; LUNs are exported to host WWPNs. Path health is checked with host-local `hvmcli storage fc --list`, `hvmcli storage fc --multipath` and `hvmcli storage multipath status`. Per-host mount status is reported by the agent as MOUNTED/WARNING/FAILED. No API is documented for these views and the path state `Bypassed` is not defined. |
| [hvmcli interfaces](https://docs.morpheusdata.com/en/9.1/tools/hvmcli/interfaces.html) | `interfaces list --filter fc` lists FC HBAs with link state on the host. No API is documented. |

Conclusion: the public API documentation does not establish an FC operational endpoint. The UI must obtain the values it displays from somewhere; candidates are undocumented fields of the host detail (for example interface or controller records), datastore location records, or an internal UI endpoint. Only a payload from the affected appliance can decide this.

## Collecting evidence: `tools/morpheus_fc_probe.py`

A standalone, standard-library tool. It is not part of the MKP.

```bash
python3 tools/morpheus_fc_probe.py --url https://morpheus.example.com \
    --server-id <affected host> [--server-id <healthy peer host>] \
    [--cluster-id <HVM cluster>] [--datastore-id <datastore>] \
    [--extra-path /path/seen/in/the/UI/{with real IDs}]
```

- GET only, bearer token prompted without echo and never stored, no cookies, redirects not followed, at most 60 requests (default 40) and 180 seconds.
- Requests per host: `/api/servers/{id}` and `/api/servers/{id}/devices`; per cluster: detail, `datastores`, `servers`; per datastore: `/api/datastores/{id}`; once: `/api/storage-servers`. `--extra-path` tests up to five same-appliance paths observed in the browser Network panel with the API token. A redirect or non-JSON body is reported as such and the body is not stored.
- The report holds every response's key paths and types, `bypass_value_paths` (where any value mentions "bypass") and sanitized values of storage/FC-related objects. Credential-like keys are omitted; WWN/WWPN/WWID-like values, IP/MAC addresses and resource names become per-run pseudonyms (format and length of WWNs are kept). Short device names such as `host3` and status words are kept. The file is written with mode 0600. Review it before sharing.

Finding the UI source without exporting credentials: open the view showing the FC entries, open browser developer tools → Network → Fetch/XHR, reload, select the request whose response contains the state, and note only the method and path. Do not export HAR files, cookies or "copy as cURL".

## Implementation gate

Checks will be designed only for fields that the probe shows on the target appliance, with documented source, units and timestamps. Candidate checks, defaults and acceptance cases are listed in the project investigation notes; in summary:

- per-host FC port state against an expected set of used ports;
- per-host LUN path counts against an explicit or learned-once expected baseline, never silently re-learned from an impaired state;
- explicit reporting of missing fields, denied endpoints, unknown enums, partial pagination and stale data;
- a `Bypassed` row is not treated as a failed required path without evidence of its meaning.

If the API does not expose the operational data, the limitation will be documented and native Checkmk Linux multipath monitoring on the hypervisors remains the supplementary option.
