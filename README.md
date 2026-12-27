# ephios-depo

Depot inventory control, equipment check-out / check-in, equipment order requests, maintenance scheduling, and work orders plugin for stock [ephios](https://github.com/ephios-dev/ephios) (`>= 0.27`).

## Features

- **Depot Control Runs**: Count and inspect equipment across storage shelves, mark pieces OK, request reorders, and record control history snapshots.
- **Equipment Check-Out & Check-In**: Pack equipment against running drives (using packing lists from `ephios-resourcekits`) or check equipment out by hand, track items currently in use, and bring items back with full stock audit logging.
- **Equipment Order Requests (`DepoOrder`)**: Raise reorder requests during controls, approve or reject lines, adjust expected delivery dates, and record deliveries.
- **Maintenance Scheduling & Work Orders**: Schedule recurring or one-off maintenance plans for both equipment (`ephios-resourcekits`) and vehicles (`ephios-vehicles`), auto-maintain open work orders (`WO-*`), send due-date notifications, and execute maintenance runs with custom next-due overrides and comments.
- **Optional Deviations Integration (`ephios-deviations`)**: When `ephios-deviations` is installed and enabled, automatically report stock shortfalls on checkout, draft/publish deviations during control, check-in, and maintenance runs, display open deviations on equipment and vehicle detail pages, and optionally monitor vehicle geozone exits and low fuel levels.

## Compatibility & Companion Plugins

`ephios-depo` runs on pure stock `ephios >= 0.27` with no core patches required:

- **Required companion plugins**:
  - `ephios-resourcekits` (`ephios_resourcekits`) — Equipment inventory, storage locations, packing lists, and `MaintenancePlan`.
  - `ephios-vehicles` (`ephios_vehicles`) — Vehicles, drives (`VehicleBooking`), and vehicle detail integration hooks.
- **Optional companion plugin**:
  - `ephios-deviations` (`ephios_deviations`) — Deviation reporting and follow-up. `ephios-depo` checks, migrates, and operates cleanly with `ephios-deviations` either disabled or not installed.

## Installation

Install `ephios-depo` alongside its required companion plugins into your ephios environment:

```bash
pip install ephios-resourcekits ephios-vehicles ephios-depo
# Optional deviations integration:
pip install ephios-deviations
```

Run database migrations and enable the plugins in **Settings → Plugins**:

```bash
python -m ephios migrate
```

## Configuration

### Permissions

Assign permissions via ephios group settings:

- **Can perform a depo control** (`depo.manage_equipment`) — Access depot overview, controls, check-outs, check-ins, maintenance runs, and history.
- **Can manage equipment orders** (`depo.approve_equipment_order`, `depo.receive_equipment_order`) — Approve, reject, update expected dates, and record deliveries for equipment orders.

### Settings

All runtime settings are configured directly in the stock ephios Settings UI under **Settings → Management → Depo** (backed by `django-dynamic-preferences`) — no `settings.py` edits are required:

- **Depot geozone latitude & longitude** (`depo__geozone_latitude`, `depo__geozone_longitude`, optional): Home base coordinates in decimal degrees used by the periodic vehicle geozone and low-fuel monitor when `ephios-deviations` is enabled. Leave empty to disable automatic geozone deviation reporting.
- **Depot geozone radius (meters)** (`depo__geozone_radius_meters`, default `300`): Half-width of the home base geozone box in meters.
- **Deviation category preferences** (when `ephios-deviations` is enabled): `internal__depo_depot_deviation_type` and `internal__depo_vehicle_deviation_type` store the optional `DeviationType` primary keys pre-selected for automatic depot and vehicle deviations.

## Development & Testing

```bash
pytest
```

## License

MIT — see [LICENSE](LICENSE).
