# Genisom XG01 L1

The L1 adapter reads joint telemetry over the vendor UDP protocol. The visual navigation profile also pairs the front camera with odometry and IMU data for CloudRobo Track Flash. This integration was developed for an Ubuntu 22.04 x86-64 host with Python 3.12. Hardware and CloudRobo validation apply to the device and service version used for each run.

## Layout

Genisom models use separate subdirectories in `src/cloudrobo_r2c/robots/genisom/`, `src/cloudrobo_r2c/config/genisom/`, `examples/genisom/`, and `tests/genisom/`. Each model registers its own adapter names in the R2C package's `pyproject.toml`. L1 registers these profiles.

| Profile | Configuration in `config/genisom/l1/` | Purpose |
| --- | --- | --- |
| `genisom_l1` | `genisom_l1.yaml` | Joint telemetry and local control |
| `genisom_l1_vln` | `genisom_l1_vln.yaml` | Front camera, odometry, and visual navigation |
| `genisom_l1_safety` | `genisom_l1_safety.yaml` | Cloud sample with a site-approved action manifest |
| `genisom_l1_stand` | `genisom_l1_stand.yaml` | Single-stand CloudRobo skill |

All device profiles default to `runtime.dry_run: true` and `hardware.config.allow_motion: false`. The simulator has its own configuration so that local tests can exercise actions without a device.

## Verify locally

Use the repository development installation with the R2C `client` and `cloud-adapter` extras. Run the following from the repository root.

```sh
python -m pytest packages/cloudrobo-r2c/tests/genisom/l1 -q
python packages/cloudrobo-r2c/examples/genisom/l1/genisom_l1_cloud_adapter.py --rounds 2
```

The second command serializes two cycles of three correlation markers offline. For a device session, use the matching CloudRobo instance bundle obtained through the authorized platform channel. The installed `genisom-l1` command can read device status, and `genisom-l1-vln` provides the `inspect`, `cloud`, `safety`, and `stand` subcommands. The installed `genisom-l1-keyboard` command defaults to the simulator. See each command's `--help` for profile options.

The cloud sample can also respond to new observations using the entries in a matching site-approved manifest. `site_actions.template.json` is a blank manifest template. The site-approved manifest and evidence for the three safe locations are maintained with the applicable device review. Validate the session in dry run before any separately authorized on-site execution.
