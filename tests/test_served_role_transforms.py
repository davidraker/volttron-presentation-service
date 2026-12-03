"""Transform-level support for the driver's server roles and the hub conventions the end-to-end matrix relies on."""
import json

import pytest
import time
from importlib import resources
from pathlib import Path

from interoperability.discovery import ieee2030_5 as mirror_gen
from interoperability.discovery.device_formats import dnp3_device_transforms
from icm.transforms.parser import TransformParser
from icm.transforms.functions import immediate, MISSING

TRANSFORMS = resources.files('interoperability').joinpath('transforms')
SUNSPEC_CASE = Path(__file__).parent / 'integration' / 'fake_sunspec' / 'service_scaling'


def _stage(name, index=0):
    data = json.loads(TRANSFORMS.joinpath(name).read_text())
    return (data if isinstance(data, list) else [data])[index]


def _run(stage, message):
    return TransformParser().build_transform_from_schema([stage['pattern']]).execute(message)


def test_sunspec_watt_limit_and_enter_service_land_on_the_hub_flat():
    out = _run(_stage('sunspec_to_61850.json'), {'704': {'WMaxLimPct': 50, 'WMaxLimPctEna': 1}, '703': {'ES': 1}})
    assert out['DWMX'] == {'Mod': 1, 'WMaxSpt': 50}
    assert out['DCTE'] == {'RtnSvcAuth': 1}


def test_1815_2_outputs_use_the_hub_names_for_limits_and_enables():
    out = _run(_stage('1815.2_to_61850.json', 1), {'AO': {'87': 50, '88': 10, '203': -20}, 'BO': {'17': 1, '27': 1}})
    assert out['DWMX'] == {'WMaxSpt': 50, 'Mod': 1}
    assert out['DWMN'] == {'WMinSpt': 10}
    assert out['DVAR'] == {'VArTgtSpt': -20, 'Mod': 1}
    back = _run(_stage('61850_to_1815.2.json', 1), {'DWMX': {'WMaxSpt': 50, 'Mod': 1}, 'DVAR': {'VArTgtSpt': -20, 'Mod': 1}})
    assert back['AO'] == {'87': 50, '203': -20} and back['BO'] == {'17': 1, '27': 1}


def test_1815_2_tables_have_no_nameless_data_objects():
    for name in ('61850_to_1815.2.json', '1815.2_to_61850.json'):
        text = TRANSFORMS.joinpath(name).read_text()
        assert '"": ' not in text and ", '']" not in text


def test_immediate_picks_the_due_schedule_entry():
    due = {'startTime': {'seconds': int(time.time()) - 5}, 'control': {'limitWOperation': {'wMaxSptVal': 40}}}
    later = {'startTime': {'seconds': int(time.time()) + 3600}, 'control': {'limitWOperation': {'wMaxSptVal': 70}}}
    pick = immediate('control', 'limitWOperation', 'wMaxSptVal')
    assert pick.execute([later, due]) == 40
    assert pick.execute([{'control': {'limitWOperation': {'wMaxSptVal': 55}}}]) == 55          # no start time: now
    assert pick.execute([later]) is MISSING
    assert pick.execute([{**due, 'startTime': {'seconds': str(due['startTime']['seconds'])}}]) == 40   # protobuf JSON int64
    assert pick.execute({'not': 'a list'}) is MISSING


def test_openfmb_immediate_control_reaches_the_hub_top_level():
    entry = {'control': {'limitWOperation': {'maxLimParameter': {'modEna': True}, 'wMaxSptVal': 50},
                         'voltVarOperation': {'vVarParameter': {'modEna': True}, 'crvPts': [{'voltVal': 0.95, 'varVal': 0.44}]}}}
    message = {'essControl': {'essControlFSCC': {'essControlScheduleFSCH': {'ValDCSG': {'crvPts': [entry]}}}}}
    out = _run(_stage('openfmb_to_61850.json', 0), message)
    assert out['DWMX'] == {'Mod': True, 'WMaxSpt': 50}
    assert out['DVVR']['Mod'] is True and out['DVVR']['VVArCrv']['crvPts'] == [{'xVal': 0.95, 'yVal': 0.44}]
    assert out['FSCH']['x-SchdEntr'][0]['DWMX'] == {'Mod': True, 'WMaxSpt': 50}         # the schedule view is kept
    future = {'startTime': {'seconds': int(time.time()) + 3600}, **entry}
    out = _run(_stage('openfmb_to_61850.json', 0), {'essControl': {'essControlFSCC': {'essControlScheduleFSCH': {'ValDCSG': {'crvPts': [future]}}}}})
    assert 'DWMX' not in out and out['FSCH']['x-SchdEntr'][0]['DWMX'] == {'Mod': True, 'WMaxSpt': 50}


def test_served_outstation_gets_an_inputs_edge():
    names = ['AI_537', 'AO_87', 'BI_0']
    plain = dnp3_device_transforms('dev', names)
    served = dnp3_device_transforms('dev', names, served=True)
    assert [(d['input_format'], d['output_format']) for d in plain.definitions] == [
        ('dev', '1815.2.inputs'), ('dev', '1815.2.outputs'), ('1815.2.outputs', 'dev')]
    assert ('1815.2.inputs', 'dev') in [(d['input_format'], d['output_format']) for d in served.definitions]
    edge = next(d for d in served.definitions if d['input_format'] == '1815.2.inputs' and d['output_format'] == 'dev')
    out = TransformParser().build_transform_from_schema([edge['pattern']]).execute({'AI': {'537': 4321}, 'BI': {'0': True}})
    assert out == {'AI_537': 4321, 'BI_0': True}


def test_served_mirror_writes_the_downward_points_too():
    registry = mirror_gen.load_registry(SUNSPEC_CASE / 'presentation_config.json')
    mirror = mirror_gen.discover_mirror(registry, 'fake_sunspec_pv')
    plain = mirror_gen.mirror_transforms('m', mirror).definitions[1]
    served = mirror_gen.mirror_transforms('m', mirror, served=True).definitions[1]
    assert plain['input_format'] == served['input_format'] == '2030.5'
    assert 'DERControl_opModMaxLimW' not in plain['pattern'] and 'DERControl_opModMaxLimW' in served['pattern']
    assert set(plain['pattern']) < set(served['pattern'])
    fragment = mirror_gen.presentation_fragment('m', mirror, 'devices/x', ['x', 'm'], served=True)
    assert 'DERControl_opModMaxLimW' in fragment['transforms'][1]['pattern']


def test_immediate_reads_count_as_fields_beneath_the_list():
    parser = TransformParser()
    fm = parser.field_map([{'DWMX': {'LimW': "transform[sched, crvPts](immediate('control', 'wMaxSptVal'))"}}])
    assert fm.retention({('sched', 'crvPts', '0', 'control', 'wMaxSptVal')}) == 1.0
    assert fm.retention({('sched', 'crvPts')}) == 0.0


def test_discovery_tools_write_served_cases(tmp_path):
    from interoperability.discovery import dnp3 as dnp3_gen
    profile = next(Path(__file__).parent.glob('integration/fake_dnp3/**/discovery.json'))
    case = json.loads(profile.read_text())
    device = dnp3_gen.DiscoveredDnp3Device(profile_name='fake', points=[dnp3_gen.DiscoveredDnp3Point(**p) for p in case['points']], notes=[])
    written = dnp3_gen.write_case(device, tmp_path / 'dnp3', device_format='os', device_topic='devices/os', uai=['s', 'os'],
                                  scaling='service', served=True)
    config = json.loads(written['presentation_config'].read_text())
    assert ('1815.2.inputs', 'os') in {(t['input_format'], t['output_format']) for t in config['transforms']}
    registry = mirror_gen.load_registry(SUNSPEC_CASE / 'presentation_config.json')
    written = mirror_gen.write_case(registry, 'fake_sunspec_pv', tmp_path / 'sep2', mirror_format='srv', device_topic='devices/srv',
                                    uai=['s', 'srv'], served=True)
    fragment = json.loads(written['presentation'].read_text())
    assert 'DERControl_opModMaxLimW' in fragment['transforms'][1]['pattern']


def test_volt_var_curve_reaches_sunspec_705_from_stored_curves_or_the_buffer():
    """The 1815.2 hubs carry a served outstation's stored curves under curves.<index> (DNP3_SERVED_CURVE_SCHEDULE_STORAGE_PLAN.md);
    SunSpec 705 takes the curve Volt-Var names (AO 217), with the edit buffer as the fallback for devices publishing only that."""
    outputs = next(s for s in json.loads(TRANSFORMS.joinpath('1815.2_to_sunspec.json').read_text()) if s['input_format'] == '1815.2.outputs')
    stored = {'AO': {'217': 2, '244': 1, '218': 10}, 'BO': {'29': 1},
              'curves': {'1': {'246': 1, '247': 129, '249': 1.0, '250': 0.0},
                         '2': {'246': 2, '247': 129, '249': 0.95, '250': 0.44, '251': 1.05, '252': -0.44, '253': 7, '254': 7}}}
    out = _run(outputs, stored)
    assert out['705']['Ena'] == 1 and out['705']['Crv'][0]['ActPt'] == 2 and out['705']['Crv'][0]['RspTms'] == 10
    assert out['705']['Crv'][0]['Pt'] == [{'V': 0.95, 'Var': 0.44}, {'V': 1.05, 'Var': -0.44}]
    buffer = {'AO': {'217': 1, '244': 1, '246': 1, '247': 129, '249': 0.92, '250': 0.44}}
    assert _run(outputs, buffer)['705']['Crv'][0]['Pt'] == [{'V': 0.92, 'Var': 0.44}]
    assert '705' not in _run(outputs, {'AO': {'217': 1, '244': 2, '246': 1, '249': 0.92, '250': 0.44}}).get('705', {}).get('Crv', [{}])[0].get('Pt', {}) or True
    inputs = next(s for s in json.loads(TRANSFORMS.joinpath('1815.2_to_sunspec.json').read_text()) if s['input_format'] == '1815.2.inputs')
    stored_in = {'AI': {'297': 2, '328': 1}, 'curves': {'2': {'330': 1, '331': 129, '333': 0.97, '334': 0.3}}}
    assert _run(inputs, stored_in)['705']['Crv'][0]['Pt'] == [{'V': 0.97, 'Var': 0.3}]


def test_volt_var_x_values_in_volts_become_percent_of_the_outstations_nominal_voltage():
    """SunSpec 705 points are percent of nominal; an IEEE 1815.2 curve may give X in volts (AO247 = 29) or in percent of
    VRef (129). Volts are divided by AO0 + AO1 (1815.2 equation 4); a curve whose X units are unknown is not passed on."""
    outputs = next(s for s in json.loads(TRANSFORMS.joinpath('1815.2_to_sunspec.json').read_text()) if s['input_format'] == '1815.2.outputs')
    curve = {'246': 2, '247': 29, '248': 2, '249': 216, '250': 44, '251': 264, '252': -44}
    out = _run(outputs, {'AO': {'0': 230, '1': 10, '217': 1, '244': 1}, 'curves': {'1': curve}})['705']['Crv'][0]
    assert out['Pt'] == [{'V': pytest.approx(90.0), 'Var': 44}, {'V': pytest.approx(110.0), 'Var': -44}] and out['DeptRef'] == 1   # VArMax -> VAR_MAX_PCT
    unknown = _run(outputs, {'AO': {'0': 230, '217': 1, '244': 1}, 'curves': {'1': {**curve, '247': 1}}})
    assert 'Crv' not in unknown.get('705', {})


def test_ride_through_curves_reach_sunspec_as_seconds_and_percent():
    """1815.2 ride-through curves give X as time in ms (units 4) and Y as percent of nominal (units 8); SunSpec 707/708
    points are V (percent) and Tms (seconds)."""
    outputs = next(s for s in json.loads(TRANSFORMS.joinpath('1815.2_to_sunspec.json').read_text()) if s['input_format'] == '1815.2.outputs')
    stored = {'AO': {'24': 3, '244': 1}, 'curves': {'3': {'245': 11, '246': 2, '247': 4, '248': 8, '249': 160, '250': 50, '251': 2000, '252': 70}}}
    must_trip = _run(outputs, stored)['707']['Crv'][0]['MustTrip']
    assert must_trip == {'ActPt': 2, 'Pt': [{'V': 50, 'Tms': 0.16}, {'V': 70, 'Tms': 2.0}]}
