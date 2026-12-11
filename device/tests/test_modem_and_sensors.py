from coldchain.modem import ModemInfo, normalize, parse_cpsi, parse_csq, parse_mmcli, parse_qeng, rat_from_mode
from coldchain.sensors import DS18B20, parse_w1_slave

# Sample lines in the formats documented by SIMCom and Quectel. Replace or extend these with
# what your own modem prints (docs/connectivity.md), so the parsers are tested on real output.


def test_simcom_sim7600_reports_tenths_of_a_db():
    info = parse_cpsi("+CPSI: LTE,Online,310-410,0x1A2B,26718465,123,EUTRAN-BAND12,5110,5,5,-94,-850,-545,15")
    assert (info.rat, info.rsrq_db, info.rsrp_dbm, info.rssi_dbm, info.sinr_db) == ("LTE", -9.4, -85.0, -54.5, 15.0)
    assert info.cell_id == "26718465" and info.operator == "310-410"


def test_simcom_sim7000_cat_m1_reports_whole_db():
    info = parse_cpsi("+CPSI: LTE CAT-M1,Online,310-410,0x1816,27447553,329,EUTRAN-BAND13,5230,3,3,-11,-82,-56,12")
    assert (info.rat, info.rsrq_db, info.rsrp_dbm, info.rssi_dbm, info.sinr_db) == ("LTE-M", -11.0, -82.0, -56.0, 12.0)


def test_simcom_no_service():
    info = parse_cpsi("+CPSI: NO SERVICE,Online")
    assert info.rat == "unknown" and info.rsrp_dbm is None


def test_quectel_servingcell_lte_and_emtc():
    lte = parse_qeng(
        '+QENG: "servingcell","NOCONN","LTE","FDD",310,410,1A2B3C4,123,5110,12,5,5,1A2B,-95,-11,-65,8,10,20,-'
    )
    assert (lte.rat, lte.rsrp_dbm, lte.rsrq_db, lte.rssi_dbm, lte.sinr_db, lte.cell_id) == (
        "LTE",
        -95,
        -11,
        -65,
        8,
        "1A2B3C4",
    )
    emtc = parse_qeng(
        '+QENG: "servingcell","NOCONN","eMTC","FDD",310,410,1A2B3C4,123,5110,12,5,5,1A2B,-101,-13,-75,140,10,20,-'
    )
    assert emtc.rat == "LTE-M" and emtc.sinr_db == 8.0  # Quectel 0..250 encoding: 140 / 5 - 20


def test_csq_fallback():
    assert parse_csq("+CSQ: 20,99").rssi_dbm == -73
    assert parse_csq("+CSQ: 99,99").rssi_dbm is None


def test_mmcli():
    info = parse_mmcli(
        {"modem": {"generic": {"access-technologies": ["lte"]}, "3gpp": {"operator-code": "310410"}}},
        {"modem": {"signal": {"lte": {"rsrp": "-97.00", "rsrq": "-11.00", "snr": "8.00", "rssi": "--"}}}},
    )
    assert (info.rat, info.rsrp_dbm, info.rsrq_db, info.sinr_db, info.rssi_dbm) == ("LTE", -97, -11, 8, None)


def test_impossible_values_become_null_instead_of_being_sent():
    info = normalize(ModemInfo(rsrp_dbm=12.0, rsrq_db=99.0, sinr_db=-99.0))
    assert (info.rsrp_dbm, info.rsrq_db, info.sinr_db) == (None, None, None)


def test_rat_names():
    assert [
        rat_from_mode(m) for m in ("LTE", "LTE CAT-M1", "LTE NB-IOT", "CAT-NB", "WCDMA", "GSM", "NR5G-SA", "?")
    ] == ["LTE", "LTE-M", "NB-IoT", "NB-IoT", "WCDMA", "GSM", "NR", "unknown"]


def test_metrics_leave_out_raw_and_operator():
    assert set(ModemInfo(rat="LTE").metrics()) == {"rat", "rsrp_dbm", "rsrq_db", "sinr_db", "rssi_dbm", "cell_id"}


def test_w1_slave_parsing():
    ok = "72 01 4b 46 7f ff 0e 10 57 : crc=57 YES\n72 01 4b 46 7f ff 0e 10 57 t=23125\n"
    assert parse_w1_slave(ok) == 23.125
    assert parse_w1_slave(ok.replace("YES", "NO")) is None
    assert parse_w1_slave("") is None


def test_ds18b20_reads_the_first_probe_and_rejects_the_power_on_value(tmp_path):
    probe = tmp_path / "28-0123456789ab"
    probe.mkdir()
    (probe / "w1_slave").write_text("aa : crc=aa YES\naa t=4562\n")
    assert DS18B20(str(tmp_path / "28-*")).read() == 4.56
    (probe / "w1_slave").write_text("aa : crc=aa YES\naa t=85000\n")
    assert DS18B20(str(tmp_path / "28-*"), retries=1).read() is None
    assert DS18B20(str(tmp_path / "nothing-*")).read() is None
