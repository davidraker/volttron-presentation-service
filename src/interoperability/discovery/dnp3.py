"""Build platform driver registries and service configuration for an IEEE 1815.2 (MESA-DER) outstation.

DNP3 has no self-description: an integrity poll says which indexes exist in each table, and the MESA-DER
profile says what they mean. This module takes the point set from a profile file (the JSON profiles of
the IEEE 1815.2 test tool, ``data/profiles/*.json``) or from any index listing, looks each point up in
the service's IEEE 1815.2 point registry, and writes:

* a registry for the ``dnp3`` platform driver interface (group, variation, index, scaling);
* a registry for the ``fake`` interface with the profile's values as starting values, for simulation;
* the device configs for both interfaces;
* the presentation service configuration (device format, transforms, mappings) through
  :mod:`interoperability.discovery.device_formats`.

Point names are ``<table>_<index>`` (``AI_297``). Scaling: the profile's multipliers are fixed, so either
the format's transforms apply them (``service``) or the driver does (``driver``, the default). In driver mode
the registry's ``Scaling`` column carries the multiplier, which the DNP3 proxy applies in both directions and
in both roles (multiplexed buffers included); an offset goes in the ``Transform`` column (``add(...)``), which
the driver framework applies. The multiplier is never in both: the proxy and the framework would each apply it.

    PYTHONPATH=src python -m interoperability.discovery.dnp3 --profile mandatory_1547.json --out build/
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .device_formats import (DNP3_GROUPS, SCALING_MODES, device_format_declaration, dnp3_device_transforms,
                             dnp3_point_definition, dnp3_scaling, resource_mappings)

#: Default DNP3 variation requested per table: doubles for analogs, with-flags for binaries and counters.
DEFAULT_VARIATIONS = {'AI': 6, 'AO': 4, 'BI': 2, 'BO': 2, 'CTR': 1}
TABLE_TYPES = {'AI': 'float', 'AO': 'float', 'BI': 'boolean', 'BO': 'boolean', 'CTR': 'int'}


@dataclass
class DiscoveredDnp3Point:
    name: str                # AI_297
    table: str
    index: int
    uid: str                 # IEC 61850 style identifier from the profile
    description: str
    units: str
    multiplier: float
    offset: float
    writable: bool
    value: Any               # profile value or default, raw (unscaled)
    mandatory: bool


@dataclass
class DiscoveredDnp3Device:
    points: list[DiscoveredDnp3Point]
    profile_name: str
    notes: list[str] = field(default_factory=list)

    @property
    def point_names(self) -> list[str]:
        return [p.name for p in self.points]

    def scaled_value(self, point: DiscoveredDnp3Point) -> Any:
        if isinstance(point.value, bool) or not isinstance(point.value, (int, float)):
            return point.value
        return round(point.value * point.multiplier + point.offset, 6)


def discover_indexes(indexes_by_table: dict[str, list[int]], values: dict[str, Any] | None = None,
                     profile_name: str = 'indexes') -> DiscoveredDnp3Device:
    """Describe a point set given as ``{'AI': [2, 3, ...], 'BI': [...]}``, e.g. the result of an integrity poll,
    using the IEEE 1815.2 point registry for meaning. Unknown indexes are reported and skipped."""
    values = values or {}
    points, notes, unknown = [], [], {}
    for table, indexes in indexes_by_table.items():
        for index in sorted(set(indexes)):
            name = f'{table}_{index}'
            try:
                definition = dnp3_point_definition(name)
            except ValueError:
                unknown.setdefault(table, []).append(index)
                continue
            multiplier, offset = dnp3_scaling(name)
            value = values.get(name, definition.default)
            if table in ('BI', 'BO'):
                value = bool(value) if value is not None else False
            elif value is None:
                value = 0
            points.append(DiscoveredDnp3Point(
                name=name, table=table, index=index, uid=definition.uid, description=definition.name.split('.')[0].strip(),
                units=definition.units or '', multiplier=multiplier, offset=offset, writable=table in ('AO', 'BO'),
                value=value, mandatory=bool(definition.mandatory_1547 or definition.mandatory_1815)))
    for table, missing in unknown.items():       # one note per table, as ranges: a scan can report hundreds of vendor points
        notes.append(f'{table}: {len(missing)} index{"es" if len(missing) != 1 else ""} not in the IEEE 1815.2 point list, skipped: {index_ranges(missing)}')
    return DiscoveredDnp3Device(points, profile_name, notes)


def index_ranges(indexes: list[int]) -> str:
    """[1, 2, 3, 7, 10, 11] -> '1-3, 7, 10-11'."""
    runs, start, prev = [], None, None
    for i in sorted(set(indexes)) + [None]:
        if start is None:
            start = prev = i
        elif i is not None and i == prev + 1:
            prev = i
        else:
            runs.append(str(start) if start == prev else f'{start}-{prev}')
            start = prev = i
    return ', '.join(runs)


def discover_profile(path: str | Path) -> DiscoveredDnp3Device:
    """Point set of an IEEE 1815.2 test-tool profile file."""
    data = json.loads(Path(path).read_text())
    indexes: dict[str, list[int]] = {}
    values: dict[str, Any] = {}
    for table in DNP3_GROUPS:
        entries = data.get(table)
        if entries is None:
            continue
        rows = entries.get('points', []) if isinstance(entries, dict) else entries
        for row in rows:
            index = int(row['point_index'])
            indexes.setdefault(table, []).append(index)
            if row.get('value') is not None:
                values[f'{table}_{index}'] = row['value']
    return discover_indexes(indexes, values, Path(path).stem)


# ------------------------------------------------------------------------------------------- registries
def is_nameplate(point: DiscoveredDnp3Point) -> bool:
    """Nameplate data of the 1815.2 profile: ratings (DGEN/DSTO 'Nameplate ...'), the 'Supports ... Mode' capability
    flags, and the profile header (MESA). Read once at setup, never polled."""
    if point.writable:
        return False
    desc = point.description or ''
    return desc.startswith('Nameplate') or desc.startswith('Supports ') or point.uid.split('.')[0] == 'MESA'


def dnp3_registry_rows(device: DiscoveredDnp3Device, scaling: str, variations: dict[str, int] | None = None) -> list[dict]:
    variations = {**DEFAULT_VARIATIONS, **(variations or {})}
    rows = []
    for p in device.points:
        transform = ''
        if scaling == 'driver' and p.offset:
            transform = f'add({p.offset!r})'        # the multiplier is the Scaling column's, applied by the proxy
        rows.append({'point_name': p.uid, 'volttron_point_name': p.name, 'object_group': DNP3_GROUPS[p.table],
                     'variation': variations[p.table], 'index': p.index,
                     'scaling': p.multiplier if scaling == 'driver' else 1, 'units': p.units,
                     'writable': 'TRUE' if p.writable else 'FALSE', 'data_source': 'poll_once' if is_nameplate(p) else 'short_poll',
                     'transform': transform, 'notes': p.description})
    return rows


def store_registry_rows(stores, scaling: str, variations: dict[str, int] | None = None) -> list[dict]:
    """Registry rows for a served outstation's store rows (``dnp3_builder.StoreRow``): the written point's address, the
    read-back's under ``readback_*``, ``mux_area`` and ``mux_slot``; served, writable, scaled like the written point."""
    variations = {**DEFAULT_VARIATIONS, **(variations or {})}
    rows = []
    for store in stores:
        table, index = store.written.split('_')
        definition = dnp3_point_definition(store.written)
        multiplier, offset = dnp3_scaling(store.written)
        transform = ''
        if scaling == 'driver' and offset:
            transform = f'add({offset!r})'          # the multiplier is the Scaling column's, applied by the proxy
        rows.append({'point_name': store.uid, 'volttron_point_name': store.name, 'object_group': DNP3_GROUPS[table],
                     'variation': variations[table], 'index': int(index),
                     'scaling': multiplier if scaling == 'driver' else 1, 'units': definition.units or '',
                     'writable': 'TRUE', 'data_source': 'server', 'transform': transform,
                     'notes': f'{store.description} (stored {store.area} {store.slot})' if store.slot != 'selector' else store.description,
                     **store.columns()})
    return rows


def with_mux_columns(rows: list[dict]) -> list[dict]:
    """Every row with the multiplexing columns present (empty on wire rows), so a CSV has one header."""
    from .dnp3_builder import MUX_COLUMNS
    return [{**row, **{c: row.get(c, '') for c in MUX_COLUMNS}} for row in rows]


#: Registry columns of a served point's range for the master's writes, in the units of the Scaling column.
RANGE_COLUMNS = ('minimum', 'maximum')


def with_range_columns(rows: list[dict], limits: dict[str, Any] | None = None) -> list[dict]:
    """Every row with ``minimum`` and ``maximum``: the range a master may write to an analog output, in the units the
    row's ``scaling`` gives (the point definition's wire range times the multiplier in driver mode, the wire range itself
    in service mode). Empty on every other row, and on store rows (the multiplexer's buffers).

    ``limits`` narrows the standard's range to the device's own: ``{point: (minimum, maximum)}`` or
    ``{point: {'minimum': .., 'maximum': ..}}``, the point named by its identifier (``DWMX.WLimPct``) or its name
    (``AO_87``), in the same units. A limit must lie inside the standard's range, and the minimum may not exceed the maximum."""
    wanted = _limits(limits or {}, rows)
    out = []
    for row in rows:
        row = {**row, 'minimum': '', 'maximum': ''}
        name = row.get('volttron_point_name') or ''
        if name.startswith('AO_') and not row.get('mux_area'):
            definition = dnp3_point_definition(name)
            factor = float(row.get('scaling') or 1)
            low, high = (_scaled(definition.minimum, factor), _scaled(definition.maximum, factor))
            chosen_low, chosen_high = wanted.get(name, (None, None))
            row['minimum'] = low if chosen_low is None else chosen_low
            row['maximum'] = high if chosen_high is None else chosen_high
            if row['minimum'] == '' or row['maximum'] == '':
                row['minimum'] = row['maximum'] = ''
        out.append(row)
    return out


def _scaled(value, factor: float):
    return '' if value is None else float(f'{float(value) * factor:.12g}')       # no float noise (2147483647 x 0.1)


def _limits(limits: dict, rows: list[dict]) -> dict[str, tuple]:
    """The ``limits`` as ``{point name: (minimum, maximum)}``, checked against the standard's range."""
    by_uid = {row.get('point_name'): row for row in rows if row.get('volttron_point_name', '').startswith('AO_') and not row.get('mux_area')}
    by_name = {row['volttron_point_name']: row for row in by_uid.values()}
    resolved = {}
    for key, limit in limits.items():
        row = by_name.get(key) or by_uid.get(key)
        if row is None:
            raise ValueError(f'limits: {key!r} is not an analog output of this outstation (name it by identifier or as AO_<index>)')
        low, high = (limit.get('minimum'), limit.get('maximum')) if isinstance(limit, dict) else tuple(limit)
        definition = dnp3_point_definition(row['volttron_point_name'])
        factor = float(row.get('scaling') or 1)
        floor, ceiling = _scaled(definition.minimum, factor), _scaled(definition.maximum, factor)
        tolerance = 1e-9 * max(abs(float(floor or 0)), abs(float(ceiling or 0)), 1.0)
        if low is not None and floor != '' and float(low) < float(floor) - tolerance:
            raise ValueError(f'limits: {key} minimum {low} is below the standard\'s {floor}')
        if high is not None and ceiling != '' and float(high) > float(ceiling) + tolerance:
            raise ValueError(f'limits: {key} maximum {high} is above the standard\'s {ceiling}')
        if (low if low is not None else floor) != '' and (high if high is not None else ceiling) != '' and \
                float(low if low is not None else floor) > float(high if high is not None else ceiling):
            raise ValueError(f'limits: {key} minimum {low} is above its maximum {high}')
        resolved[row['volttron_point_name']] = (low, high)
    return resolved


def fake_registry_rows(device: DiscoveredDnp3Device, scaling: str) -> list[dict]:
    rows = []
    for p in device.points:
        value = p.value if scaling == 'service' else device.scaled_value(p)
        kind = TABLE_TYPES[p.table]
        if kind == 'boolean':
            value = bool(value)
        elif kind == 'int' and isinstance(value, (int, float)):
            value = int(value)
        elif kind == 'float' and scaling == 'service' and isinstance(value, (int, float)) and float(value).is_integer():
            value, kind = int(value), 'int'                 # raw DNP3 analogs are integers
        rows.append({'point_name': p.uid, 'volttron_point_name': p.name, 'units': p.units, 'units_details': p.description,
                     'writable': 'TRUE' if p.writable else 'FALSE', 'starting_value': value, 'type': kind,
                     'notes': f'DNP3 {p.table} {p.index}' + (f', multiplier {p.multiplier}' if p.multiplier != 1 else '')})
    return rows


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def device_config(driver: str, registry_name: str, *, interval: float = 5, outstation_ip: str = '127.0.0.1',
                  port: int = 20000, master_id: int = 2, outstation_id: int = 1) -> dict:
    remote: dict[str, Any] = {'driver_type': driver}
    if driver == 'dnp3':
        # The keys of volttron-lib-dnp3-driver 2.x (Dnp3RemoteConfig); the proxy-based interface binds no local
        # address, so the old master_ip is not emitted.
        remote.update({'outstation_ip': outstation_ip, 'port': port, 'master_id': master_id, 'outstation_id': outstation_id})
    return {'driver_type': driver, 'remote_config': remote, 'registry_config': f'config://{registry_name}',
            'interval': interval, 'publish_depth_first_all': True, 'timezone': 'UTC'}


def write_case(device: DiscoveredDnp3Device, out: Path, *, device_format: str, device_topic: str, uai: list[str],
               scaling: str, outstation_ip: str = '127.0.0.1', port: int = 20000, master_id: int = 2,
               outstation_id: int = 1, alias_formats: dict[str, str] | None = None, served: bool = False) -> dict[str, Path]:
    """Write the device's registries, driver configs and presentation fragment. A ``served`` device is an outstation the
    platform itself serves (the DNP3 driver's outstation role), whose inputs the platform writes."""
    out.mkdir(parents=True, exist_ok=True)
    alias_formats = alias_formats or {'der_sunspec': 'sunspec', 'der_2030_5': '2030.5', 'der_61850': '61850'}
    stem = device_format
    written: dict[str, Path] = {}
    written['fake_registry'] = out / f'{stem}.fake.csv'
    write_csv(written['fake_registry'], fake_registry_rows(device, scaling))
    written['dnp3_registry'] = out / f'{stem}.dnp3.csv'
    write_csv(written['dnp3_registry'], dnp3_registry_rows(device, scaling))
    written['fake_device'] = out / f'{stem}.fake.device.json'
    written['fake_device'].write_text(json.dumps(device_config('fake', f'registry_configs/{stem}.fake.csv'), indent=2) + '\n')
    written['dnp3_device'] = out / f'{stem}.dnp3.device.json'
    written['dnp3_device'].write_text(json.dumps(device_config(
        'dnp3', f'registry_configs/{stem}.dnp3.csv', outstation_ip=outstation_ip, port=port, master_id=master_id,
        outstation_id=outstation_id), indent=2) + '\n')
    built = dnp3_device_transforms(device_format, device.point_names, scaling=scaling, served=served)
    config = {'formats': {device_format: device_format_declaration(device.point_names, scaling)},
              'transforms': built.definitions,
              'mappings': resource_mappings(device_format, device_topic, uai, alias_formats)}
    written['presentation_config'] = out / 'presentation_config.json'
    written['presentation_config'].write_text(json.dumps(config, indent=2) + '\n')
    written['discovery'] = out / 'discovery.json'
    written['discovery'].write_text(json.dumps({'profile': device.profile_name, 'scaling': scaling,
                                                'points': [vars(p) for p in device.points],
                                                'notes': device.notes + built.notes}, indent=2, default=str) + '\n')
    written['store_script'] = out / 'store_configs.sh'
    written['store_script'].write_text(f'''#!/usr/bin/env bash
# Store the IEEE 1815.2 device ({device.profile_name}) into a running platform. Pass "fake" (default) or "dnp3".
set -euo pipefail
cd "$(dirname "$0")"
DRIVER="${{1:-fake}}"
vctl config store platform.driver registry_configs/{stem}.$DRIVER.csv {stem}.$DRIVER.csv --csv
vctl config store platform.driver {device_topic} {stem}.$DRIVER.device.json
vctl config store platform.presentation config presentation_config.json
''')
    return written


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--profile', type=Path, required=True, help='IEEE 1815.2 test-tool profile JSON')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--scaling', choices=SCALING_MODES, default='driver', help='who applies the multipliers: the driver (Transform column) or the service (its format transform)')
    parser.add_argument('--format-name', default='dnp3_device')
    parser.add_argument('--device-topic', default='devices/site1/feeder1/der')
    parser.add_argument('--uai', default='site1/der')
    parser.add_argument('--outstation-ip', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=20000)
    parser.add_argument('--served', action='store_true', help='the platform serves this outstation (driver_role outstation): its inputs are written by the platform')
    args = parser.parse_args(argv)
    device = discover_profile(args.profile)
    written = write_case(device, args.out, device_format=args.format_name, device_topic=args.device_topic,
                         uai=args.uai.split('/'), scaling=args.scaling, outstation_ip=args.outstation_ip, port=args.port,
                         served=args.served)
    print(f'{device.profile_name}: {len(device.points)} points, scaling by {args.scaling}')
    for name, path in written.items():
        print(f'  {name:<20} {path}')
    for note in device.notes:
        print(f'  note: {note}')


if __name__ == '__main__':
    main()
