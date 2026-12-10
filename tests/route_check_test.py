import copy
from io import StringIO
import json
import logging
import syslog
import sys
import time
from sonic_py_common import device_info
from unittest.mock import ANY, MagicMock, call, patch
from tests.route_check_test_data import (
    APPL_DB, MULTI_ASIC, NAMESPACE, DEFAULTNS, ARGS, ASIC_DB, CONFIG_DB,
    DEFAULT_CONFIG_DB, APPL_STATE_DB, DESCR, OP_DEL, OP_SET, PRE, RESULT, RET, TEST_DATA,
    UPD, FRR_ROUTES, FRR_FAILED_ROUTES
)

import pytest

logger = logging.getLogger(__name__)

sys.path.append("scripts")
import route_check

current_test_data = None
selector_returned = None
subscribers_returned = {}
db_conns = {}

def set_test_case_data(ctdata):
    global current_test_data, db_conns, selector_returned, subscribers_returned
    current_test_data = ctdata
    selector_returned = None
    subscribers_returned = {}

def recursive_update(d, t):
    assert type(t) is dict
    for k in t.keys():
        if type(t[k]) is not dict:
            d.update(t)
            return
        if k not in d:
            d[k] = {}
        recursive_update(d[k], t[k])

class Table:
    def __init__(self, db, tbl):
        self.db = db
        self.tbl = tbl
        self.data = copy.deepcopy(self.get_val(current_test_data[PRE], [db["namespace"], db["name"], tbl]))

    def update(self):
        t = copy.deepcopy(self.get_val(current_test_data.get(UPD, {}),
            [self.db["namespace"], self.db["name"], self.tbl, OP_SET]))
        drop = copy.deepcopy(self.get_val(current_test_data.get(UPD, {}),
                        [self.db["namespace"], self.db["name"], self.tbl, OP_DEL]))
        if t:
            recursive_update(self.data, t)

        for k in drop:
            self.data.pop(k, None)
        return (list(t.keys()), list(drop.keys()))

    def get_val(self, d, keys):
        for k in keys:
            d = d[k] if k in d else {}
        return d

    def getKeys(self):
        return list(self.data.keys())

    def get(self, key):
        ret = copy.deepcopy(self.data.get(key, {}))
        return (True, ret)

    def hget(self, key, field):
        ret = copy.deepcopy(self.data.get(key, {}).get(field, {}))
        return True, ret

def conn_side_effect(arg, _1, _2, namespace):
    return db_conns[namespace][arg]

def init_db_conns(namespaces):
    for ns in namespaces:
        db_conns[ns] = {
            "APPL_DB": {"namespace": ns, "name": APPL_DB},
            "ASIC_DB": {"namespace": ns, "name": ASIC_DB},
            "APPL_STATE_DB": {"namespace": ns, "name": APPL_STATE_DB},
            "CONFIG_DB": ConfigDB(ns)
            }

def table_side_effect(db, tbl):
    if not tbl in db.keys():
        db[tbl] = Table(db, tbl)
    return db[tbl]


class MockSelector:
    TIMEOUT = 1
    EMULATE_HANG = False

    def __init__(self):
        self.select_state = 0
        self.select_cnt = 0
        self.subs = None
        logger.debug("Mock Selector constructed")

    def addSelectable(self, subs):
        self.subs = subs
        return 0

    def select(self, timeout):
        # Toggle between good & timeout
        #
        state = self.select_state
        self.subs.update()

        if MockSelector.EMULATE_HANG:
            time.sleep(60)

        if self.select_state == 0:
            self.select_state = self.TIMEOUT
        else:
            time.sleep(timeout / 1000.0)

        return (state, None)


class MockSubscriber:
    def __init__(self, db, tbl):
        self.state = PRE
        self.db = db
        self.tbl = tbl
        self.mock_tbl = table_side_effect(self.db, self.tbl)
        self.set_keys = list(self.mock_tbl.data.keys())
        self.del_keys = []

    def update(self):
        if self.state == PRE:
            s_keys, d_keys = self.mock_tbl.update()
            self.set_keys += s_keys
            self.del_keys += d_keys
            self.state = UPD

    def pop(self):
        v = None
        if self.set_keys:
            op = OP_SET
            k = self.set_keys.pop(0)
            v = self.mock_tbl.get(k)[1]
        elif self.del_keys:
            op = OP_DEL
            k = self.del_keys.pop(0)
        else:
            k = ""
            op = ""

        return (k, op, v)

def subscriber_side_effect(db, tbl):
    global subscribers_returned
    key = "db_{}_{}_tbl_{}".format(db["namespace"], db["name"], tbl)
    subscribers_returned[key] = MockSubscriber(db, tbl)
    return subscribers_returned[key]

def select_side_effect():
    global selector_returned

    selector_returned = MockSelector()
    return selector_returned

def config_db_side_effect(namespace):
    return db_conns[namespace]["CONFIG_DB"]

class ConfigDB:
    def __init__(self, namespace):
        self.namespace = namespace
        self.name = CONFIG_DB
        self.db = current_test_data.get(PRE, {}).get(namespace, {}).get(CONFIG_DB, DEFAULT_CONFIG_DB) if current_test_data is not None else DEFAULT_CONFIG_DB

    def get_table(self, table):
        return self.db.get(table, {})

    def get_entry(self, table, key):
        return self.get_table(table).get(key, {})

def set_mock(mock_table, mock_conn, mock_sel, mock_subs, mock_config_db):
    mock_conn.side_effect = conn_side_effect
    mock_table.side_effect = table_side_effect
    mock_sel.side_effect = select_side_effect
    mock_subs.side_effect = subscriber_side_effect
    mock_config_db.side_effect = config_db_side_effect

class TestRouteCheck(object):
    @staticmethod
    def extract_namespace_from_args(args):
        # args: ['show', 'ip', 'route', '-n', 'asic0', 'json'],
        for i, arg in enumerate(args):
            if arg == "-n" and i + 1 < len(args):
                return args[i + 1]
        return DEFAULTNS

    def setup(self):
        pass

    def init(self):
        route_check.UNIT_TESTING = 1
        route_check.FRR_WAIT_TIME = 0

    @pytest.fixture
    def force_hang(self):
        old_timeout = route_check.TIMEOUT_SECONDS
        route_check.TIMEOUT_SECONDS = 5
        MockSelector.EMULATE_HANG = True

        yield

        route_check.TIMEOUT_SECONDS = old_timeout
        MockSelector.EMULATE_HANG = False

    @pytest.fixture
    def mock_dbs(self):
        with patch("route_check.swsscommon.DBConnector") as mock_conn, \
             patch("route_check.swsscommon.Table") as mock_table, \
             patch("route_check.swsscommon.Select") as mock_sel, \
             patch("route_check.swsscommon.SubscriberStateTable") as mock_subs, \
             patch("sonic_py_common.multi_asic.connect_config_db_for_ns") as mock_config_db, \
             patch("route_check.swsscommon.NotificationProducer"):
            device_info.get_platform = MagicMock(return_value='unittest')
            set_mock(mock_table, mock_conn, mock_sel, mock_subs, mock_config_db)
            yield

    def test_subscriber_wait_collects_later_updates(self):
        now = [0.0]
        selector = MagicMock()
        subscriber = MagicMock()
        route = (
            'SAI_OBJECT_TYPE_ROUTE_ENTRY:{"dest":"192.0.2.0/24",'
            '"switch_id":"oid:0x1","vr":"oid:0x2"}'
        )
        pending = []

        def select(timeout):
            if selector.select.call_count > 1:
                pending.extend([(route, OP_SET, []), ("", "", [])])
            now[0] += 0.4 if timeout > 400 else timeout / 1000.0

        def pop():
            return pending.pop(0) if pending else ("", "", [])

        selector.select.side_effect = select
        subscriber.pop.side_effect = pop
        with patch("route_check.time.monotonic", side_effect=lambda: now[0]):
            adds, deletes = route_check.get_subscribe_updates(selector, subscriber)

        assert selector.select.call_args_list[0].args == (1000,)
        assert selector.select.call_count == 3
        assert now[0] == pytest.approx(1.0)
        assert adds == ["192.0.2.0/24"]
        assert deletes == []

    def test_subscriber_wait_is_bounded_with_continuous_updates(self):
        now = [0.0]
        selector = MagicMock()
        subscriber = MagicMock()
        route = 'SAI_OBJECT_TYPE_ROUTE_ENTRY:{"dest":"192.0.2.0/24"}'

        def pop():
            now[0] += 0.25
            return route, OP_DEL, []

        subscriber.pop.side_effect = pop
        with patch("route_check.time.monotonic", side_effect=lambda: now[0]):
            adds, deletes = route_check.get_subscribe_updates(selector, subscriber)

        assert now[0] == 1
        assert subscriber.pop.call_count == 4
        assert adds == []
        assert deletes == ["192.0.2.0/24"] * 4

    @pytest.mark.parametrize("second, expected", [
        ({}, {}),
        ({"missed_ROUTE_TABLE_routes": ["192.0.2.0/24"]},
         {"missed_ROUTE_TABLE_routes": ["192.0.2.0/24"]}),
        ({"missed_ROUTE_TABLE_routes": ["198.51.100.0/24"]}, {}),
        ({"Unaccounted_ROUTE_ENTRY_TABLE_entries": ["192.0.2.0/24"]}, {}),
    ])
    @pytest.mark.parametrize("namespace", ["", "asic1"])
    def test_confirms_same_database_mismatch(self, namespace, second, expected):
        first = {"missed_ROUTE_TABLE_routes": ["192.0.2.0/24"]}
        with patch("route_check.get_route_db_mismatches",
                   side_effect=[(first, [], [], []), (second, [], [], [])]) as compare, \
                patch("route_check.check_frr_pending_routes", return_value=([], [])) as frr, \
                patch("route_check.is_bgp_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.time.sleep") as sleep:
            result, _, _ = route_check.check_routes_for_namespace(namespace)

        assert result == expected
        assert compare.call_args_list == [call(namespace), call(namespace)]
        frr.assert_called_once_with(namespace)
        sleep.assert_called_once_with(2)

    def test_no_confirmation_for_clean_scan(self):
        first = {}
        with patch("route_check.get_route_db_mismatches",
                   return_value=(first, [], [], [])) as compare, \
                patch("route_check.check_frr_pending_routes", return_value=([], [])), \
                patch("route_check.is_bgp_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.time.sleep") as sleep:
            result, _, _ = route_check.check_routes_for_namespace("asic1")

        assert result == first
        compare.assert_called_once_with("asic1")
        sleep.assert_not_called()

    @pytest.mark.parametrize("suppress_pending", [False, True])
    def test_confirmation_does_not_repeat_or_suppress_frr_failure(self, suppress_pending):
        first = {"missed_ROUTE_TABLE_routes": ["192.0.2.0/24"]}
        calls = MagicMock()
        with patch("route_check.get_route_db_mismatches",
                   side_effect=[(first, [], [], []), ({}, [], [], [])]) as compare, \
                patch("route_check.check_frr_pending_routes",
                      return_value=([], ["198.51.100.0/24"])) as frr, \
                patch("route_check.check_frr_failed_routes",
                      return_value=["198.51.100.0/24"]) as failed, \
                patch("route_check.is_bgp_suppress_fib_pending_enabled",
                      return_value=suppress_pending) as gate, \
                patch("route_check.mitigate_installed_not_offloaded_frr_routes") as mitigate, \
                patch("route_check.time.sleep"):
            calls.attach_mock(compare, "compare")
            calls.attach_mock(frr, "frr")
            calls.attach_mock(failed, "failed")
            result, _, _ = route_check.check_routes_for_namespace("asic1")

        assert result == {"failed_FRR_routes": ["198.51.100.0/24"]}
        gate.assert_called_once_with("asic1")
        mitigate.assert_not_called()
        if suppress_pending:
            frr.assert_called_once_with("asic1")
            failed.assert_not_called()
        else:
            failed.assert_called_once_with("asic1")
            frr.assert_not_called()
        assert calls.mock_calls == [
            call.frr("asic1") if suppress_pending else call.failed("asic1"),
            call.compare("asic1"), call.compare("asic1"),
        ]

    @pytest.mark.parametrize("namespace", ["", "asic1"])
    @pytest.mark.parametrize("disappears", [False, True])
    def test_mitigation_checks_database_after_frr_polling(self, mock_dbs, namespace, disappears):
        prefix = "192.0.2.0/24"
        asic_key = route_check.ASIC_KEY_PREFIX + json.dumps(
            {"dest": prefix}, separators=(",", ":"))
        set_test_case_data({PRE: {namespace: {
            APPL_DB: {"ROUTE_TABLE": {prefix: {"ifname": "Ethernet0"}}},
            ASIC_DB: {"ASIC_STATE": {asic_key: {}}},
            CONFIG_DB: {"DEVICE_METADATA": {"localhost": {"suppress-fib-pending": "enabled"}}},
        }}})
        init_db_conns([namespace])
        asic_table = table_side_effect(db_conns[namespace]["ASIC_DB"], "ASIC_STATE")
        frr_missing = [{
            "prefix": prefix, "protocol": "bgp", "vrfName": "default",
            "selected": True, "offloaded": False,
        }]

        def poll(ns):
            assert ns == namespace
            if disappears:
                asic_table.data.pop(asic_key, None)
            return {prefix: frr_missing}

        with patch("route_check.get_frr_routes_parallel", side_effect=poll) as frr, \
                patch("route_check.is_bgp_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.get_subscribe_updates", return_value=([], [])), \
                patch("route_check.swsscommon.NotificationProducer") as producer, \
                patch("route_check.time.sleep"):
            result, adds, deletes = route_check.check_routes_for_namespace(namespace)

        expected = {"missed_FRR_routes": frr_missing}
        if disappears:
            expected["missed_ROUTE_TABLE_routes"] = [prefix]
            producer.assert_not_called()
        else:
            producer.return_value.send.assert_called_once_with("SWSS_RC_SUCCESS", prefix, ANY)
        assert result == expected
        assert adds == deletes == []
        assert frr.call_args_list == [call(namespace)] * route_check.FRR_CHECK_RETRIES

    @pytest.mark.parametrize("latest, should_mitigate", [
        ({"missed_ROUTE_TABLE_routes": ["198.51.100.0/24"]}, False),
        ({"Unaccounted_ROUTE_ENTRY_TABLE_entries": ["198.51.100.0/24"]}, False),
        ({}, True),
    ])
    def test_confirmation_mitigation_uses_latest_database_state(self, latest, should_mitigate):
        first = {"missed_ROUTE_TABLE_routes": ["192.0.2.0/24"]}
        frr_missing = [{"prefix": "198.51.100.0/24", "protocol": "bgp"}]
        with patch("route_check.get_route_db_mismatches", side_effect=[
                (first, [], [], ["192.0.2.0/24"]),
                (latest, [], [], ["198.51.100.0/24"]),
             ]), \
                patch("route_check.check_frr_pending_routes", return_value=(frr_missing, [])) as frr, \
                patch("route_check.is_bgp_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.is_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.mitigate_installed_not_offloaded_frr_routes") as mitigate, \
                patch("route_check.time.sleep"):
            result, _, _ = route_check.check_routes_for_namespace("asic1")

        assert result == {"missed_FRR_routes": frr_missing}
        frr.assert_called_once_with("asic1")
        if should_mitigate:
            mitigate.assert_called_once_with("asic1", frr_missing, ["198.51.100.0/24"])
        else:
            mitigate.assert_not_called()

    def test_confirmation_keeps_namespaces_separate(self):
        mismatch = {"missed_ROUTE_TABLE_routes": ["192.0.2.0/24"]}
        samples = {
            "asic0": iter([(mismatch, [], [], []), ({}, [], [], [])]),
            "asic1": iter([
                ({"missed_ROUTE_TABLE_routes": ["198.51.100.0/24"]}, [], [], []),
                (mismatch, [], [], []),
            ]),
        }

        def compare(namespace):
            return next(samples[namespace])

        with patch("route_check.get_route_db_mismatches", side_effect=compare), \
                patch("route_check.check_frr_pending_routes", return_value=([], [])), \
                patch("route_check.is_bgp_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.multi_asic.get_namespace_list", return_value=["asic0", "asic1"]), \
                patch("route_check.time.sleep"):
            ret, results = route_check.check_routes(route_check.multi_asic.DEFAULT_NAMESPACE)

        assert (ret, results) == (0, None)

    @pytest.mark.parametrize("namespace", ["", "asic1"])
    @pytest.mark.parametrize("operation", [OP_SET, OP_DEL])
    @pytest.mark.parametrize("boundary", ["select_at_deadline", "select_after_deadline", "during_drain"])
    @pytest.mark.parametrize("persistent", [False, True])
    def test_confirmation_with_matching_notification_buffered_at_deadline(
            self, namespace, operation, boundary, persistent):
        prefix = "192.0.2.0/24"
        category = ("missed_ROUTE_TABLE_routes" if operation == OP_SET
                    else "Unaccounted_ROUTE_ENTRY_TABLE_entries")
        initial_asic = [] if operation == OP_SET else [prefix]
        appl_routes = [prefix] if operation == OP_SET else []
        confirmed_asic = initial_asic if persistent else appl_routes
        route = 'SAI_OBJECT_TYPE_ROUTE_ENTRY:{"dest":"' + prefix + '"}'
        pending = [(route, operation, [])]
        if boundary == "during_drain":
            pending.insert(0, ('SAI_OBJECT_TYPE_ROUTE_ENTRY:{"dest":"198.51.100.0/24"}',
                               operation, []))
        now = [0.0]
        config_db = MagicMock()
        config_db.get_entry.return_value = {}
        config_db.get_table.return_value = {}
        first_selector, second_selector = MagicMock(), MagicMock()
        first_subscriber, second_subscriber = MagicMock(), MagicMock()

        def select(timeout):
            assert timeout == 1000
            if boundary != "during_drain":
                now[0] += 1.01 if boundary == "select_after_deadline" else 1.0

        def pop():
            now[0] += 1.0
            return pending.pop(0)

        def confirm_wait(seconds):
            now[0] += seconds

        def finish_window(timeout):
            now[0] += timeout / 1000.0

        first_selector.select.side_effect = select
        second_selector.select.side_effect = finish_window
        first_subscriber.pop.side_effect = pop
        samples = []
        compare = route_check.get_route_db_mismatches

        def compare_and_record(ns):
            sample = compare(ns)
            samples.append(sample[0])
            return sample

        with patch("route_check.get_asicdb_routes", side_effect=[
                (first_selector, first_subscriber, initial_asic),
                (second_selector, second_subscriber, confirmed_asic),
             ]) as asic, \
                patch("route_check.get_appdb_routes", return_value=appl_routes) as appl, \
                patch("route_check.get_interfaces", return_value=[]), \
                patch("route_check.filter_out_vnet_routes", side_effect=lambda ns, routes: routes), \
                patch("route_check.filter_out_standalone_tunnel_routes", side_effect=lambda ns, routes: routes), \
                patch("route_check.filter_out_soc_ip_routes", side_effect=lambda ns, routes: routes), \
                patch("route_check.filter_out_local_interfaces", side_effect=lambda ns, routes: routes), \
                patch("route_check.filter_out_voq_neigh_routes", side_effect=lambda ns, routes: routes), \
                patch("route_check.filter_out_vlan_neigh_route_miss",
                      side_effect=lambda ns, missing, extra: (missing, extra)), \
                patch("route_check.get_route_db_mismatches", side_effect=compare_and_record), \
                patch("route_check.check_frr_pending_routes", return_value=([], [])) as frr, \
                patch("route_check.is_bgp_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.multi_asic.connect_config_db_for_ns", return_value=config_db), \
                patch("route_check.time.monotonic", side_effect=lambda: now[0]), \
                patch("route_check.time.sleep", side_effect=confirm_wait) as sleep:
            result, _, _ = route_check.check_routes_for_namespace(namespace)

        expected = {category: [prefix]} if persistent else {}
        assert samples == [{category: [prefix]}, expected]
        assert result == expected
        assert pending == [(route, operation, [])]
        assert first_subscriber.pop.call_count == (1 if boundary == "during_drain" else 0)
        assert asic.call_args_list == [call(namespace), call(namespace)]
        assert appl.call_args_list == [call(namespace), call(namespace)]
        frr.assert_called_once_with(namespace)
        sleep.assert_called_once_with(route_check.ROUTE_CONFIRM_WAIT_SECS)

    @pytest.mark.parametrize("error", [RuntimeError("database read failed"), TimeoutError("deadline")])
    def test_confirmation_errors_remain_failures(self, error):
        first = {"missed_ROUTE_TABLE_routes": ["192.0.2.0/24"]}
        with patch("route_check.get_route_db_mismatches",
                   side_effect=[(first, [], [], []), error]), \
                patch("route_check.check_frr_pending_routes", return_value=([], [])), \
                patch("route_check.is_bgp_suppress_fib_pending_enabled", return_value=True), \
                patch("route_check.multi_asic.get_namespace_list", return_value=["asic1"]), \
                patch("route_check.time.sleep"), \
                patch("route_check.print_message") as log:
            ret, _ = route_check.check_routes("asic1")

        assert ret == -1
        assert any("Error processing namespace asic1" in str(c) for c in log.call_args_list)

    @pytest.mark.parametrize("test_num", TEST_DATA.keys())
    def test_route_check(self, mock_dbs, test_num):
        logger.debug("test_route_check: test_num={}".format(test_num))
        self.init()
        ret = 0
        ct_data = TEST_DATA[test_num]
        set_test_case_data(ct_data)
        self.run_test(ct_data)

    def run_test(self, ct_data):
        with patch('sys.argv', ct_data[ARGS].split()), \
            patch('sonic_py_common.multi_asic.get_namespace_list', return_value= ct_data[NAMESPACE]), \
            patch('sonic_py_common.multi_asic.is_multi_asic', return_value= ct_data[MULTI_ASIC]), \
            patch('route_check.subprocess.check_output', side_effect=lambda *args, **kwargs: self.mock_check_output(ct_data, *args, **kwargs)), \
            patch('route_check.mitigate_installed_not_offloaded_frr_routes', side_effect=lambda *args, **kwargs: None), \
            patch('route_check.load_db_config', side_effect=lambda: init_db_conns(ct_data[NAMESPACE])):

            ret, res = route_check.main()
            self.assert_results(ct_data, ret, res)

    def mock_check_output(self, ct_data, *args, **kwargs):
        ns = self.extract_namespace_from_args(args[0])
        cmd_str = ' '.join(args[0])
        if 'show runningconfiguration bgp' in cmd_str:
            return 'bgp suppress-fib-pending'
        elif 'failed' in cmd_str:
            # Return failed routes for 'show ip route json failed' command
            routes = ct_data.get(FRR_FAILED_ROUTES, {}).get(ns, {})
            return json.dumps(routes)
        else:
            routes = ct_data.get(FRR_ROUTES, {}).get(ns, {})
            return json.dumps(routes)

    def assert_results(self, ct_data, ret, res):
        expect_ret = ct_data.get(RET, 0)
        expect_res = ct_data.get(RESULT, None)

        if res:
            logger.debug("res={}".format(json.dumps(res, indent=4)))
        if expect_res:
            logger.debug("expect_res={}".format(json.dumps(expect_res, indent=4)))

        assert ret == expect_ret
        assert res == expect_res

    def test_timeout(self, mock_dbs, force_hang):
        # Test timeout
        ex_raised = False
        # Use an expected failing test case to trigger the select
        ct_data = TEST_DATA['2']
        set_test_case_data(ct_data)
        try:
            with patch('sys.argv', [route_check.__file__.split('/')[-1]]), \
                patch('route_check.is_bgp_suppress_fib_pending_enabled', return_value=True), \
                patch('route_check.check_frr_pending_routes', return_value=([], [])), \
                patch('route_check.load_db_config', side_effect=lambda: init_db_conns(ct_data[NAMESPACE])):

                ret, res = route_check.main()

        except Exception as err:
            ex_raised = True
            expect = "timeout occurred"
            ex_str = str(err)
            assert ex_str == expect, "{} != {}".format(ex_str, expect)
        assert ex_raised, "Exception expected"

    def test_logging(self):
        # Test print_msg
        route_check.PRINT_MSG_LEN_MAX = 5
        msg = route_check.print_message(syslog.LOG_ERR, "abcdefghi")
        assert len(msg) == 5
        msg = route_check.print_message(syslog.LOG_ERR, "ab")
        assert len(msg) == 2
        msg = route_check.print_message(syslog.LOG_ERR, "abcde")
        assert len(msg) == 5
        msg = route_check.print_message(syslog.LOG_ERR, "a", "b", "c", "d", "e", "f")
        assert len(msg) == 5

    def test_mitigate_routes(self, mock_dbs):
        namespace = DEFAULTNS
        missed_frr_rt = [ { 'prefix': '192.168.0.1', 'protocol': 'bgp' } ]
        rt_appl = [ '192.168.0.1' ]
        init_db_conns([namespace])
        with patch('sys.stdout', new_callable=StringIO) as mock_stdout:
            route_check.mitigate_installed_not_offloaded_frr_routes(namespace, missed_frr_rt, rt_appl)
        # Verify that the stdout are suppressed in this function
        assert not mock_stdout.getvalue()
