from __future__ import annotations

from ting_recorder import rest


def user(**device):
    d = {"serialNumber": "TNG1", "version": "SparkFault 2.6.17", "siteId": 42, "isFire": False,
         "hasFrozenPipe": False, "fireHazardStatus": {"efhStatus": {"status": "NoHazards", "level": None},
                                                      "ufhStatus": {"status": "Normal", "level": None}}}
    d.update(device)
    return {"devices": [d, {"name": "no serial"}]}


def test_device_states_and_conditions():
    cond = {"currentTemperatures": {"42": 6.5}, "currentOutageRisks": {"42": {"level": 12}},
            "devices": [{"serialNumber": "TNG1", "fireHazardStatus": {
                "efhStatus": {"status": "ElevatedSuspicious", "level": 2}}}]}
    st = rest.device_states(user(), cond)["TNG1"]
    assert st.hazard == "elevated_suspicious" and st.efh_level == 2.0
    assert st.outdoor_c == 6.5 and st.outage_risk == 12.0 and st.firmware == "SparkFault 2.6.17"
    assert rest.HAZARD_STATES[st.hazard] == 3


def test_hazard_states():
    assert rest.hazard_state(user()["devices"][0]) == "no_hazards"
    assert rest.hazard_state({"isFire": True}) == "fire_hazard"
    assert rest.hazard_state({"fireHazardStatus": {"learningMode": True}}) == "learning"
    assert rest.hazard_state({"fireHazardStatus": {"ufhStatus": {"status": "PowerQualityHazard"}}}) == \
        "power_quality_hazard"
    assert rest.hazard_state({"fireHazardStatus": {"efhStatus": {"status": "SomethingNew"}}}) == "unknown"
    assert rest.hazard_state({}) == "unknown"


def test_notification_times():
    n = rest.notification({"id": 7, "eventType": "PowerOutage", "eventTimestampUtc": "0001-01-01T00:00:00",
                           "eventTimestampLocal": "2026-11-09T07:00:00-05:00", "serialNumber": "TNG1",
                           "title": "Power outage", "message": "x" * 900})
    assert n is not None and n.ts_ms == 1794225600000 and n.id == "7" and len(n.message) == 500
    assert rest.notification({"eventType": "Sag"}) is None
    assert rest.notification({"id": 1, "eventTimestampUtc": "0001-01-01T00:00:00"}) is None


def test_device_list_ignores_junk():
    assert [d["serialNumber"] for d in rest.devices(user())] == ["TNG1"]
    assert rest.devices(None) == [] and rest.devices({"devices": "x"}) == []
