from __future__ import annotations

from rerack.models import Drive, MediaType, Protocol
from rerack.smart import attach, parse_smartctl

from .conftest import make_asset

ATA = {
    "device": {"name": "/dev/sda", "type": "sat", "protocol": "ATA"},
    "model_name": "ST8000NM0055-1RM112",
    "serial_number": "ZA1ABCDE",
    "user_capacity": {"blocks": 15628053168, "bytes": 8001563222016},
    "rotation_rate": 7200,
    "smart_status": {"passed": True},
    "power_on_time": {"hours": 41000},
    "ata_smart_attributes": {
        "table": [
            {"id": 5, "name": "Reallocated_Sector_Ct", "raw": {"value": 16, "string": "16"}},
            {"id": 9, "name": "Power_On_Hours", "raw": {"value": 41000}},
            {"id": 197, "name": "Current_Pending_Sector", "raw": {"value": 8}},
            {"id": 240, "name": "Head_Flying_Hours", "raw": {"value": 1}},
        ]
    },
}

SAS = {
    "device": {"name": "/dev/sdb", "type": "scsi", "protocol": "SCSI"},
    "scsi_vendor": "SEAGATE",
    "scsi_model_name": "ST4000NM0025",
    "serial_number": "ZC1SAS",
    "user_capacity": {"bytes": 4000787030016},
    "rotation_rate": 7200,
    "smart_status": {"passed": True},
    "scsi_grown_defect_list": 3,
    "scsi_error_counter_log": {"read": {"total_uncorrected_errors": 2}, "write": {"total_uncorrected_errors": 1}},
    "temperature": {"current": 31},
    "power_on_time": {"hours": 30000},
}

NVME = {
    "device": {"name": "/dev/nvme0", "type": "nvme", "protocol": "NVMe"},
    "model_name": "SAMSUNG MZWLJ3T8HBLS",
    "serial_number": "S4NVME",
    "nvme_total_capacity": 3840755982336,
    "smart_status": {"passed": False},
    "nvme_smart_health_information_log": {
        "critical_warning": 0,
        "available_spare": 100,
        "percentage_used": 7,
        "media_errors": 0,
        "power_on_hours": 21000,
    },
}


def test_ata():
    d = parse_smartctl(ATA)
    assert d.serial == "ZA1ABCDE" and d.protocol is Protocol.SATA and d.media is MediaType.HDD
    assert d.capacity_bytes == 8001563222016
    assert d.smart == {"smart_5_raw": 16, "smart_9_raw": 41000, "smart_197_raw": 8}
    assert d.power_on_hours == 41000 and not d.failure_predicted


def test_sas_log_pages_map_to_ata_equivalents():
    d = parse_smartctl(SAS)
    assert d.protocol is Protocol.SAS and d.manufacturer == "SEAGATE" and d.model == "ST4000NM0025"
    assert d.smart["smart_5_raw"] == 3 and d.smart["smart_187_raw"] == 3 and d.smart["smart_194_raw"] == 31
    assert d.smart["smart_9_raw"] == 30000


def test_nvme():
    d = parse_smartctl(NVME)
    assert d.protocol is Protocol.NVME and d.media is MediaType.SSD
    assert d.capacity_bytes == 3840755982336
    assert d.nvme["percentage_used"] == 7
    assert d.power_on_hours == 21000
    assert d.failure_predicted and d.health == "Critical"


def test_attach_by_serial():
    a = make_asset(drives=[Drive("ZA1ABCDE"), Drive("OTHER")])
    n = attach([a], [parse_smartctl(ATA), parse_smartctl(NVME)])
    assert n == 1
    assert a.drives[0].smart["smart_5_raw"] == 16
    assert a.drives[0].protocol is Protocol.SATA
    assert a.drives[1].smart == {}
