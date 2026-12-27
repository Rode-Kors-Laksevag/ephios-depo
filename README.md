# ephios-depot

Standalone depot plugin for stock [ephios](https://github.com/ephios-dev/ephios) (`>= 0.27`): equipment inventory, storage locations, packing lists (with PDF export), depot control, check-out / check-in, order requests, maintenance scheduling, and work orders.

## Features

- **Equipment Inventory & Storage Locations**: Track equipment across shelf locations (`Equipment`, `EquipmentLocation`), stock counts with minimum stock thresholds and restock notifications, per-item contents with quantities and expiry dates (`EquipmentContent`), and full stock audit history (`EquipmentLog`).
- **Packing Lists & PDF Export**: Organize equipment into **Required equipment** and **Consider bringing** sections with Markdown descriptions, per-list content amounts, list copying, and multi-page ReportLab PDF exports.
- **Depot Control Runs**: Count and inspect equipment across storage shelves, mark pieces OK, flag low stock findings, request reorders, and record full control history snapshots.
- **Equipment Check-Out & Check-In**: Check equipment out using packing lists or by hand, track items currently in use on the depot board, and bring items back with full stock audit logging.
- **Equipment Order Requests (`DepotOrder`)**: Raise reorder requests (`PO-*`) during controls, approve or reject lines, adjust expected delivery dates, and record deliveries.
- **Maintenance Scheduling & Work Orders**: Schedule recurring or one-off maintenance plans (powered by stock `django-recurrence`), automatically maintain open work orders (`WO-*`), send due-date notifications, and execute maintenance runs with custom next-due overrides and comments.
- **Optional Integrations**: Works 100% standalone on pure stock ephios, and automatically integrates when optional plugins (`ephios-vehicles`, `ephios-deviations`, `ephios-documents`) are also installed and enabled.

## Installation

Install `ephios-depot` into your stock ephios environment:

```bash
pip install ephios-depot
python -m ephios migrate
```

Then enable **Depot** in **Settings -> Management -> General -> Enabled plugins**.

## Configuration

### Permissions

Assign permissions via ephios group settings:

- **Can view equipment** (`depot.view_equipment`, `depot.view_equipment_location`)
- **Can edit equipment** (`depot.add_equipment`, `depot.change_equipment`, `depot.delete_equipment`, and location permissions)
- **Can view / edit packing lists** (`depot.view_equipment_list`, `depot.add_equipment_list`, `depot.change_equipment_list`, `depot.delete_equipment_list`)
- **Can perform a depot control** (`depot.manage_equipment`) — Access depot overview, controls, check-outs, check-ins, maintenance runs, and history.
- **Can manage equipment orders** (`depot.approve_equipment_order`, `depot.receive_equipment_order`) — Approve, reject, update expected dates, and record deliveries for equipment orders.

## Development & Testing

```bash
pytest
```

## License

MIT — see [LICENSE](LICENSE).
