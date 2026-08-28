# gcp-backup-toolkit

Command-line utilities for auditing persistent disk backup coverage on Google Cloud.

The script inventories persistent disks and their associated snapshot schedules, then reports any disk with no schedule attached. It expects a GCP project ID and credentials with read access to Compute Engine resources.

## Scripts

| Script | Purpose |
|---|---|
| `gcp-snapshot-audit` | Reports snapshot schedules and disks lacking one |

## Requirements

- Python 3.9+
- `google-cloud-compute` Python package
- A GCP service account or user credentials with `compute.disks.list` and `compute.resourcePolicies.list` permissions
- `gcloud` CLI configured, or a service account key available via `GOOGLE_APPLICATION_CREDENTIALS`

## Usage

```bash
python gcp-snapshot-audit.py --project my-gcp-project
```

Optional flags:

```bash
python gcp-snapshot-audit.py --project my-gcp-project --zone us-central1-a --output report.csv
```

These scripts are generalised from production data-protection work and contain no customer data or site-specific configuration.
