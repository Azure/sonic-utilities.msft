"""Counter cache tests independent of switch hardware and Redis."""

import datetime
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
import types
from unittest import mock

import pytest


SCRIPTS = ("dropstat", "flow_counters_stat", "intfstat", "pfcstat",
           "pg-drop", "portstat", "queuestat", "tunnelstat")
CLASSES = {
    "intfstat": "Intfstat", "pfcstat": "Pfcstat", "portstat": "Portstat",
    "queuestat": "Queuestat", "tunnelstat": "Tunnelstat",
}


@pytest.fixture
def load_script(monkeypatch, tmp_path):
    """Stub only switch integration; execute the real scripts and JSON helpers."""
    for name in ("UTILITIES_UNIT_TESTING", "UTILITIES_UNIT_TESTING_TOPOLOGY"):
        monkeypatch.delenv(name, raising=False)

    def stub(name, **attributes):
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    multi_asic = stub("sonic_py_common.multi_asic",
                     get_external_ports=lambda ports, ns: ports,
                     is_multi_asic=lambda: False)
    device_info = stub("sonic_py_common.device_info", is_chassis=lambda: False)
    stub("sonic_py_common", multi_asic=multi_asic, device_info=device_info)
    swsscommon = stub("swsscommon.swsscommon", SonicV2Connector=mock.Mock(),
                      ConfigDBConnector=mock.Mock(), CounterTable=mock.Mock(),
                      PortCounter=mock.Mock())
    stub("swsscommon", swsscommon=swsscommon)
    stub("utilities_common.db", Db=type("Db", (), {}))
    stub("utilities_common.general", load_db_config=lambda: None)
    integration = stub("utilities_common.multi_asic", MultiAsic=mock.Mock(),
                       run_on_multi_asic=lambda func: func)
    import utilities_common
    monkeypatch.setattr(utilities_common, "multi_asic", integration, raising=False)

    # Import the real serializer without leaving a stub-backed module cached.
    monkeypatch.delitem(sys.modules, "utilities_common.cli", raising=False)
    monkeypatch.delattr(utilities_common, "cli", raising=False)
    import utilities_common.cli as cli
    monkeypatch.setattr(cli.UserCache, "CACHE_DIR", str(tmp_path / "cache"))
    previous_route = sys.modules.get("flow_counter_util.route")

    def load(name):
        path = Path(__file__).resolve().parents[2] / "scripts" / name
        loader = importlib.machinery.SourceFileLoader(f"cache_test_{name}", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    yield load
    sys.modules.pop("utilities_common.cli", None)
    if previous_route is None:
        sys.modules.pop("flow_counter_util.route", None)


def counter_instance(module, name):
    """Use actual counter collection with deterministic database replies."""
    instance = object.__new__(getattr(module, CLASSES[name]))
    instance.db = mock.Mock()
    instance.db.get_all.return_value = {"Ethernet0": "oid:1"}
    instance.db.get.return_value = "17"
    instance.multi_asic = mock.Mock(display_option="all")
    instance.multi_asic.skip_display.return_value = False
    instance.multi_asic.current_namespace = None
    instance.cnstat_dict = {}
    if name == "portstat":
        counters = {field: "17" for fields in module.counter_bucket_dict.values()
                    for field in fields}
        module.CounterTable.return_value.get.return_value = (True, counters)
        instance.get_port_speed = lambda port: 100000
        instance.get_port_state = lambda port: "U"
    if name == "queuestat":
        instance.voq = False
        instance.counter_port_name_map = {"Ethernet0": "oid:port"}
        instance.port_queues_map = {"Ethernet0": {"Ethernet0:0": "oid:queue"}}

        def get(db, table, field):
            if table == module.COUNTERS_QUEUE_TYPE_MAP:
                return module.SAI_QUEUE_TYPE_UNICAST
            if table == module.COUNTERS_QUEUE_INDEX_MAP:
                return "0"
            return "17"

        instance.db.get.side_effect = get
    return instance


@pytest.mark.parametrize("name", SCRIPTS)
@pytest.mark.parametrize("payload", [
    b"\x80\x04}q\x00.",  # Binary legacy pickle.
    b"cos\nsystem\n(S'false'\ntR.",  # Legacy GLOBAL/REDUCE, never interpreted.
    b"{", b"\xff", b"[]", b"null",
])
def test_invalid_cache_fails_closed(load_script, tmp_path, name, payload):
    module = load_script(name)
    cache = tmp_path / "legacy"
    cache.write_bytes(payload)
    with mock.patch("os.system") as execute:
        with pytest.raises(SystemExit) as error:
            module.load_cached_stats(cache)
        execute.assert_not_called()
    assert str(cache) in str(error.value)
    assert "Remove this cache file and clear counters again" in str(error.value)
    assert cache.read_bytes() == payload


@pytest.mark.parametrize("name", ("intfstat", "portstat", "pfcstat", "tunnelstat"))
def test_counter_main_json_round_trip(load_script, monkeypatch, tmp_path, capsys, name):
    module = load_script(name)
    instance = counter_instance(module, name)
    monkeypatch.setattr(module, CLASSES[name], mock.Mock(return_value=instance))
    if name == "portstat":
        # Keep collection real; only the multi-ASIC dispatch is bypassed.
        instance.get_cnstat_dict = instance.get_cnstat

    monkeypatch.setattr(sys, "argv", [name, "-c"])
    with pytest.raises(SystemExit) as result:
        module.main()
    assert result.value.code == 0
    cache_files = list((tmp_path / "cache").rglob(f"{name}*"))
    cache_files = [path for path in cache_files if path.is_file()]
    assert len(cache_files) == (2 if name == "pfcstat" else 1)
    for path in cache_files:
        snapshot = json.loads(path.read_text())
        assert isinstance(snapshot["Ethernet0"], dict)
        assert "17" in snapshot["Ethernet0"].values()
        datetime.datetime.fromisoformat(snapshot["time"])

    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", [name])
    try:
        module.main()
    except SystemExit as result:
        assert result.code == 0
    output = capsys.readouterr().out
    assert "Last cached time was" in output
    assert "Ethernet0" in output
    assert " 0" in output

    cache_files[0].write_bytes(b"\x80\x04}q\x00.")
    with pytest.raises(SystemExit, match="Invalid or legacy counter cache"):
        module.main()


def test_queue_read_write_and_differences(load_script, monkeypatch, tmp_path, capsys):
    module = load_script("queuestat")
    instance = counter_instance(module, "queuestat")
    monkeypatch.setattr(module, "cnstat_fqn_file", str(tmp_path / "queuestat"), raising=False)
    instance.save_fresh_stats()
    cache = tmp_path / "queuestatEthernet0"
    snapshot = json.loads(cache.read_text())
    assert snapshot["Ethernet0:0"]["queueindex"] == "0"
    assert snapshot["Ethernet0:0"]["totalpacket"] == "17"
    assert snapshot["Ethernet0:0"]["queuetype"] == "UC"
    capsys.readouterr()
    instance.get_print_port_stat("Ethernet0", True)
    output = json.loads(capsys.readouterr().out)
    datetime.datetime.fromisoformat(output["Ethernet0"]["time"])
    assert output["Ethernet0"]["UC0"] == {
        "totalpacket": "0", "totalbytes": "0", "droppacket": "0", "dropbytes": "0"}
    instance.get_print_all_stat(False)
    assert "UC0" in capsys.readouterr().out
    cache.write_text("{")
    for read in (lambda: instance.get_print_port_stat("Ethernet0", False),
                 lambda: instance.get_print_all_stat(False)):
        with pytest.raises(SystemExit, match="Invalid or legacy counter cache"):
            read()


def test_interface_tag_merge_and_general_cache_fallback(
        load_script, monkeypatch, tmp_path, capsys):
    module = load_script("intfstat")
    instance = counter_instance(module, "intfstat")
    monkeypatch.setattr(module, "Intfstat", mock.Mock(return_value=instance))
    monkeypatch.setattr(sys, "argv", ["intfstat", "-c", "-t", "subset", "-i", "Ethernet0"])
    general = Path(module.UserCache().get_directory()) / "intfstat"
    tagged = Path(module.UserCache(tag="subset").get_directory()) / "intfstat"
    old = {"Ethernet4": dict.fromkeys(module.nstat_fields, "5"), "time": "previous"}
    general.write_text(json.dumps(old))
    tagged.write_text(json.dumps(old))
    with pytest.raises(SystemExit) as result:
        module.main()
    assert result.value.code == 0
    for path in (general, tagged):
        merged = json.loads(path.read_text())
        assert merged["Ethernet4"] == old["Ethernet4"]
        assert merged["Ethernet0"]["rx_p_ok"] == "17"
        datetime.datetime.fromisoformat(merged["time"])

    # A missing tag uses the general checkpoint, not a new zero baseline.
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["intfstat", "-t", "missing", "-i", "Ethernet0"])
    module.main()
    assert "0 packets" in capsys.readouterr().out

    general.write_bytes(b"\x80\x04}q\x00.")
    with pytest.raises(SystemExit, match="Invalid or legacy counter cache"):
        module.main()
    monkeypatch.setattr(sys, "argv", ["intfstat", "-c", "-t", "subset"])
    unchanged_tag = tagged.read_bytes()
    with pytest.raises(SystemExit, match="Invalid or legacy counter cache"):
        module.main()
    assert tagged.read_bytes() == unchanged_tag


def test_flow_cache_preserves_numeric_types_and_missing_cache(load_script, tmp_path):
    module = load_script("flow_counters_stat")
    instance = object.__new__(module.FlowCounterStats)
    instance.data_file = str(tmp_path / "flow-counter-stats")
    assert instance._load() is None
    data = {"asic0": {"dhcp": [2 ** 64 - 1, "1234", 50.25, "oid:1"]}}
    instance._save(data)
    assert json.loads(Path(instance.data_file).read_text()) == data
    assert instance._load() == data
    Path(instance.data_file).write_bytes(b"\x80\x04}q\x00.")
    with pytest.raises(SystemExit, match="Invalid or legacy counter cache"):
        instance._load()


@pytest.mark.parametrize("name", ("dropstat", "pg-drop"))
def test_drop_checkpoints_and_legacy_reader(load_script, tmp_path, capsys, name):
    module = load_script(name)
    cls = module.DropStat if name == "dropstat" else module.PgDropStat
    instance = object.__new__(cls)
    instance.port_drop_stats_file = str(tmp_path / "port-stats")
    instance.get_counts_table = mock.Mock(return_value={"Ethernet0": {"COUNTERS:oid:1": 123}})
    if name == "dropstat":
        instance.switch_drop_stats_file = str(tmp_path / "switch-stats")
        instance.gather_counters = mock.Mock(return_value=["COUNTERS:oid:1"])
        instance.get_counts = mock.Mock(return_value={"COUNTERS:oid:1": 2 ** 64 - 1})
        instance.get_switch_id = mock.Mock(return_value="oid:switch")
        instance.gather_headers = mock.Mock(return_value=["drops"])
        instance.get_port_state = mock.Mock(return_value="U")
    instance.clear_drop_counts()
    snapshot = json.loads(Path(instance.port_drop_stats_file).read_text())
    assert snapshot == {"Ethernet0": {"COUNTERS:oid:1": 123}}
    if name == "dropstat":
        assert json.loads(Path(instance.switch_drop_stats_file).read_text()) == {
            "COUNTERS:oid:1": 2 ** 64 - 1}
        instance.show_port_drop_counts(None, None)
        instance.show_switch_drop_counts(None, None)
        assert " 0" in capsys.readouterr().out
        Path(instance.switch_drop_stats_file).write_bytes(b"\x80\x04}q\x00.")
        with pytest.raises(SystemExit, match="Invalid or legacy counter cache"):
            instance.show_switch_drop_counts(None, None)
        read_port = lambda: instance.show_port_drop_counts(None, None)
    else:
        instance.header_list = ["Port", "PG0"]
        instance.header_idx_to_pos = {0: 0}
        instance.counters_db = mock.Mock()
        instance.counters_db.get.return_value = "130"
        read_port = lambda: instance.get_counters(
            "COUNTERS:", {"Ethernet0": "oid:1"}, lambda oid: 0, "drops")
        assert read_port() == ["7"]
    Path(instance.port_drop_stats_file).write_bytes(b"\x80\x04}q\x00.")
    with pytest.raises(SystemExit, match="Invalid or legacy counter cache"):
        read_port()
