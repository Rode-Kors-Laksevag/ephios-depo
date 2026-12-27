# ephios-depo

Standalone depot plugin for stock [ephios](https://github.com/ephios-dev/ephios) (`>= 0.27`): equipment inventory, storage locations, packing lists (with PDF export), depot control, check-out / check-in, order requests, maintenance scheduling, and work orders.

## Features

- **Equipment Inventory & Storage Locations**: Track equipment across shelf locations (`Equipment`, `EquipmentLocation`), stock counts with minimum stock thresholds and restock notifications, per-item contents with quantities and expiry dates (`EquipmentContent`), and full stock audit history (`EquipmentLog`).
- **Packing Lists & PDF Export**: Organize equipment into **Required equipment** and **Consider bringing** sections with Markdown descriptions, per-list content amounts, list copying, and multi-page ReportLab PDF exports.
- **Depot Control Runs**: Count and inspect equipment across storage shelves, mark pieces OK, flag low stock findings, request reorders, and record full control history snapshots.
- **Equipment Check-Out & Check-In**: Check equipment out using packing lists or by hand, track items currently in use on the depot board, and bring items back with full stock audit logging.
- **Equipment Order Requests (`DepoOrder`)**: Raise reorder requests (`PO-*`) during controls, approve or reject lines, adjust expected delivery dates, and record deliveries.
- **Maintenance Scheduling & Work Orders**: Schedule recurring or one-off maintenance plans (powered by stock `django-recurrence`), automatically maintain open work orders (`WO-*`), send due-date notifications, and execute maintenance runs with custom next-due overrides and comments.
- **Optional Integrations**: Works 100% standalone on pure stock ephios, and automatically integrates when optional plugins (`ephios-vehicles`, `ephios-deviations`, `ephios-documents`) are also installed and enabled.

## Installation

Install `ephios-depo` into your stock ephios environment:

```bash
pip install ephios-depo
python -m ephios migrate
```

Then enable **Depo Control** in **Settings -> Management -> General -> Enabled plugins**.

## Configuration

### Permissions

Assign permissions via ephios group settings:

- **Can view equipment** (`depo.view_equipment`, `depo.view_equipment_location`)
- **Can edit equipment** (`depo.add_equipment`, `depo.change_equipment`, `depo.delete_equipment`, and location permissions)
- **Can view / edit packing lists** (`depo.view_equipment_list`, `depo.add_equipment_list`, `depo.change_equipment_list`, `depo.delete_equipment_list`)
- **Can perform a depo control** (`depo.manage_equipment`) — Access depot overview, controls, check-outs, check-ins, maintenance runs, and history.
- **Can manage equipment orders** (`depo.approve_equipment_order`, `depo.receive_equipment_order`) — Approve, reject, update expected dates, and record deliveries for equipment orders.

### Settings

All runtime settings are configured directly in the stock ephios Settings UI under **Settings -> Management -> Depo** (backed by `django-dynamic-preferences`) — no `settings.py` edits are required:

- **Depot geozone latitude & longitude** (`depo__geozone_latitude`, `depo__geozone_longitude`, optional): Home base coordinates in decimal degrees used for automatic vehicle geozone and low-fuel monitoring when vehicle telemetry and deviations are enabled. Leave empty to disable.
- **Depot geozone radius (meters)** (`depo__geozone_radius_meters`, default `300`): Half-width of the home base geozone box in meters.

## Development & Testing

```bash
pytest
```

## License

MIT — see [LICENSE](LICENSE).
