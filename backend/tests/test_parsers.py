"""Golden-file tests for the pure parsers."""

from pathlib import Path

import pytest

from thermal.config import load_config
from thermal.parsers import (
    Reading,
    label_gpus,
    parse_compute_apps,
    parse_ipmi,
    parse_nvidia_gpus,
)
from thermal.collector import SSH_COMMAND
from thermal.parsers.nvidia import (
    V2_COLUMNS,
    V2_QUERY_FIELDS,
    GpuInfo,
    Unreachable,
    decode_throttle,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[2]
HOSTS_YAML = REPO_ROOT / "config" / "hosts.yaml"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text()


def by_key(readings: list[Reading]) -> dict[str, Reading]:
    return {reading.key: reading for reading in readings}


@pytest.fixture(scope="module")
def rules():
    return load_config(str(HOSTS_YAML)).workload_labels


def test_gpu_identity_and_labels_v2():
    readings, gpus, _ = parse_nvidia_gpus(fixture_text("gpu-01.nvidia_gpu_v2.txt"))

    assert gpus[0].uuid == "GPU-b8756943-7480-50ef-aedd-c199ca7b9239"
    assert gpus[0].name.startswith("NVIDIA RTX PRO 6000")

    core = by_key(readings)["gpu0.core"]
    assert (core.kind, core.unit, core.label, core.gpu_index) == (
        "gpu_core",
        "°C",
        "GPU0 core",
        0,
    )
    assert not any(r.kind == "gpu_memjct" for r in readings)


def test_query_contract_single_source():
    assert V2_COLUMNS == len(V2_QUERY_FIELDS) == 19
    assert ",".join(V2_QUERY_FIELDS) in SSH_COMMAND


def test_unreachable_line_keeps_other_gpus_v2():
    lines = fixture_text("gpu-02.nvidia_gpu_v2.txt").splitlines()
    text = "\n".join(
        lines[:2]
        + ["Unable to determine the device handle for GPU2: 0000:21:00.0: Unknown Error"]
        + lines[3:]
    )

    readings, gpus, unreachable = parse_nvidia_gpus(text)

    assert [gpu.index for gpu in gpus] == [0, 1, 3, 4]
    assert unreachable == [Unreachable(2, "0000:21:00.0")]
    assert "gpu2.core" not in by_key(readings)
    assert len(readings) == 4 * 8


def test_truncated_v2_row_is_skipped():
    """A row cut by the SSH timeout must not be parsed as another layout."""
    lines = fixture_text("gpu-02.nvidia_gpu_v2.txt").splitlines()
    truncated = ", ".join(lines[4].split(", ")[:8])
    text = "\n".join(lines[:4] + [truncated])

    readings, gpus, _ = parse_nvidia_gpus(text)

    assert [gpu.index for gpu in gpus] == [0, 1, 2, 3]
    assert not any(r.gpu_index == 4 for r in readings)
    assert len(readings) == 4 * 8


def test_extra_column_row_is_skipped():
    """A comma in the GPU name shifts columns; the row is dropped whole."""
    lines = fixture_text("gpu-02.nvidia_gpu_v2.txt").splitlines()
    shifted = lines[0].replace("Max-Q Workstation", "Max-Q, Workstation")
    assert len(shifted.split(",")) == 20

    readings, gpus, _ = parse_nvidia_gpus("\n".join([shifted] + lines[1:]))

    assert [gpu.index for gpu in gpus] == [1, 2, 3, 4]
    assert not any(r.gpu_index == 0 for r in readings)


def test_missing_name_and_decimal_throttle_mask():
    columns = fixture_text("gpu-02.nvidia_gpu_v2.txt").splitlines()[0].split(", ")
    columns[V2_QUERY_FIELDS.index("uuid")] = "N/A"
    columns[V2_QUERY_FIELDS.index("name")] = "[N/A]"
    columns[V2_QUERY_FIELDS.index("clocks_event_reasons.active")] = "4"

    _, gpus, _ = parse_nvidia_gpus(", ".join(columns))

    assert gpus[0].uuid is None
    assert gpus[0].name == "GPU0"
    assert gpus[0].throttle_mask == 4


def testlambda__gpus_v2():
    readings, gpus, unreachable = parse_nvidia_gpus(
        fixture_text("gpu-01.nvidia_gpu_v2.txt")
    )

    assert [gpu.index for gpu in gpus] == [0, 1, 2, 3, 4, 5]
    assert len(gpus) == 6
    assert unreachable == []

    readings_by_key = by_key(readings)

    gpu4 = gpus[4]
    assert gpu4.pstate == "P1"
    assert gpu4.throttle_mask == 4
    assert gpu4.pcie_gen == 5
    assert gpu4.pcie_width == 16
    assert gpu4.power_limit_w == 250.0
    assert gpu4.vram_total_mib == 97887.0
    assert gpu4.sm_clock_max_mhz == 3090.0
    assert gpus[5].pcie_width == 8

    gpu0 = gpus[0]
    assert gpu0.pstate == "P8"
    assert gpu0.throttle_mask == 0
    assert gpu0.pcie_gen == 1

    assert readings_by_key["gpu4.tlimit"].value == 17.0
    assert readings_by_key["gpu4.tlimit"].kind == "gpu_tlimit"
    assert readings_by_key["gpu4.tlimit"].unit == "°C"
    assert readings_by_key["gpu4.tlimit"].label == "GPU4 to slowdown"
    assert readings_by_key["gpu4.tlimit"].gpu_index == 4

    assert readings_by_key["gpu4.vram_used"].value == 91366.0
    assert readings_by_key["gpu4.vram_used"].kind == "gpu_vram"
    assert readings_by_key["gpu4.vram_used"].unit == "MiB"

    assert readings_by_key["gpu4.sm_clock"].value == 2287.0
    assert readings_by_key["gpu4.sm_clock"].kind == "gpu_sm_clock"
    assert readings_by_key["gpu4.sm_clock"].unit == "MHz"

    assert readings_by_key["gpu4.mem_util"].value == 50.0
    assert readings_by_key["gpu4.mem_util"].kind == "gpu_mem_util"
    assert readings_by_key["gpu4.mem_util"].unit == "%"

    # The existing five readings still come from the v2 columns.
    assert readings_by_key["gpu0.core"].value == 64.0
    assert readings_by_key["gpu0.fan_pct"].value == 47.0
    assert readings_by_key["gpu0.power"].value == 31.03
    assert readings_by_key["gpu5.util"].value == 100.0

    # temperature.memory is N/A on every card; N/A is skipped, not 0.
    assert "gpu0.memjct" not in readings_by_key

    # 6 cards x (core, tlimit, fan, power, util, mem_util, vram_used, sm_clock).
    assert len(readings) == 6 * 8


def testlambda__v2_idle():
    readings, gpus, unreachable = parse_nvidia_gpus(
        fixture_text("gpu-02.nvidia_gpu_v2.txt")
    )

    assert len(gpus) == 5
    assert unreachable == []
    assert {gpu.pstate for gpu in gpus} == {"P8"}
    assert {gpu.throttle_mask for gpu in gpus} == {0}

    readings_by_key = by_key(readings)
    assert readings_by_key["gpu0.core"].value == 27.0
    assert readings_by_key["gpu4.vram_used"].value == 91260.0
    # Idle cards still read a tlimit and a max SM clock.
    assert readings_by_key["gpu0.tlimit"].value == 65.0
    assert readings_by_key["gpu0.sm_clock"].value == 180.0


def test_decode_throttle():
    assert decode_throttle(0x4) == ["PWR CAP"]
    assert decode_throttle(0x64) == ["PWR CAP", "SW THERMAL", "HW THERMAL"]
    assert decode_throttle(0x1) == []
    assert decode_throttle(0) == []


def test_ipmilambda_():
    # A stray informational line must not become a reading.
    text = (
        fixture_text("gpu-01.ipmi_sensor.txt")
        + "Received a response from BMC at address 0x20\n"
    )
    readings = parse_ipmi(text)
    readings_by_key = by_key(readings)

    assert readings_by_key["ipmi.CPU_FAN"].value == 2400.0
    assert readings_by_key["ipmi.CPU_FAN"].kind == "fan_rpm"
    assert readings_by_key["ipmi.CPU_FAN"].unit == "RPM"
    assert readings_by_key["ipmi.CPU_FAN"].label == "CPU_FAN"
    assert readings_by_key["ipmi.CPU_FAN"].gpu_index is None

    # The '+' in the printed sensor name is part of the key.
    assert readings_by_key["ipmi.W_PUMP+"].value == 3240.0
    assert readings_by_key["ipmi.W_PUMP+"].kind == "fan_rpm"

    # A fan that reports 'na' is present but has no value.
    assert readings_by_key["ipmi.CHA_FAN1"].value is None
    assert readings_by_key["ipmi.CHA_FAN1"].kind == "fan_rpm"

    assert readings_by_key["ipmi.CPU Package Temp"].kind == "cpu_temp"
    assert readings_by_key["ipmi.CPU Package Temp"].value == 71.0
    assert readings_by_key["ipmi.CPU Package Temp"].unit == "°C"
    assert readings_by_key["ipmi.CPU Package Temp"].label == "CPU Package Temp"

    assert readings_by_key["ipmi.PCIE03 Temp"].kind == "board_temp"
    assert readings_by_key["ipmi.PCIE03 Temp"].value == 64.0

    # Only fans and temperatures survive; Volts/Watts/Amps/discrete rows do not.
    assert {r.kind for r in readings} <= {"fan_rpm", "cpu_temp", "board_temp"}
    assert {r.unit for r in readings} == {"RPM", "°C"}
    for dropped in (
        "ipmi.VCORE_0",
        "ipmi.PSU1 Power In",
        "ipmi.PSU1 Current",
        "ipmi.PSU1 Slow FAN1",
        "ipmi.CPU_ECC",
    ):
        assert dropped not in readings_by_key

    # 'na' is missing, never zero.
    assert readings_by_key["ipmi.PSU1 FAN"].value is None


def test_ipmi_sudo_error():
    assert parse_ipmi("sudo: interactive authentication is required\n") == []


def test_labelslambda_(rules):
    _, gpus, _ = parse_nvidia_gpus(fixture_text("gpu-01.nvidia_gpu_v2.txt"))
    apps = parse_compute_apps(fixture_text("gpu-01.nvidia_apps.txt"))
    ps_text = fixture_text("gpu-01.ps.txt")

    labels = label_gpus(gpus, apps, ps_text, rules)

    assert labels == {
        0: "Llama 3.3 70B",
        1: "Llama 3.3 70B",
        2: "Llama 3.3 70B",
        3: "Llama 3.3 70B",
        4: "Qwen2.5 32B",
        5: "Qwen2.5 32B",
    }


def test_labelslambda_(rules):
    _, gpus, _ = parse_nvidia_gpus(fixture_text("gpu-02.nvidia_gpu_v2.txt"))
    apps = parse_compute_apps(fixture_text("gpu-02.nvidia_apps.txt"))
    ps_text = fixture_text("gpu-02.ps.txt")

    labels = label_gpus(gpus, apps, ps_text, rules)

    assert labels == {
        0: "Qwen2.5 32B",
        1: "Qwen2.5 32B",
        2: "Qwen2.5 32B",
        3: "Qwen2.5 32B",
        4: "Idle",
    }


def test_label_unassigned():
    # The parent pid is not in the ps map, so the walk must stop gracefully
    # and no vllm serve ancestor is found.
    gpus = [GpuInfo(0, "GPU-0000-0000", "Fake GPU")]
    apps = {"GPU-0000-0000": [4242]}
    ps_text = "  4242   99999 /usr/bin/python3 -m some_other_server\n"
    rules = [load_config(str(HOSTS_YAML)).workload_labels[0]]

    labels = label_gpus(gpus, apps, ps_text, rules)

    assert labels == {0: "Unassigned"}


def test_compute_apps_ignores_non_csv_lines():
    apps = parse_compute_apps(fixture_text("gpu-02.nvidia_apps.txt"))

    assert apps == {
        "GPU-d9f545c2-15ba-560f-9ce4-7f3abde836d7": [7659],
        "GPU-33e6c315-2188-5d88-ac6f-78adf6d85919": [7753],
        "GPU-0ffe275d-12a4-5859-bb96-a14456d396d1": [7887],
        "GPU-da058950-f9cb-5500-a530-d9a6c65ca6be": [7995],
    }


@pytest.mark.parametrize(
    ("gen", "width", "pstate", "want"),
    [
        ("5", "16", "P1", (5, 16, "P1")),
        ("1", "1", "P12", (1, 1, "P12")),
        ("6", "32", "P0", (6, 32, "P0")),
        ("5", "3", "P1", (5, None, "P1")),
        ("0", "16", "P", (None, 16, None)),
        ("7", "64", "P123", (None, None, None)),
        ("5", "16", "X8", (5, 16, None)),
    ],
)
def test_pcie_and_pstate_validation(gen, width, pstate, want):
    columns = fixture_text("gpu-02.nvidia_gpu_v2.txt").splitlines()[0].split(", ")
    columns[V2_QUERY_FIELDS.index("pcie.link.gen.current")] = gen
    columns[V2_QUERY_FIELDS.index("pcie.link.width.current")] = width
    columns[V2_QUERY_FIELDS.index("pstate")] = pstate

    _, gpus, _ = parse_nvidia_gpus(", ".join(columns))

    assert (gpus[0].pcie_gen, gpus[0].pcie_width, gpus[0].pstate) == want


def test_empty_last_field_gives_no_width():
    """A row cut right after the last comma still has 19 columns."""
    line = fixture_text("gpu-01.nvidia_gpu_v2.txt").splitlines()[5].rstrip()
    truncated = line[: line.rindex(",") + 1]

    _, gpus, _ = parse_nvidia_gpus(truncated)

    assert gpus[0].pcie_width is None
    assert gpus[0].pcie_gen == 5
