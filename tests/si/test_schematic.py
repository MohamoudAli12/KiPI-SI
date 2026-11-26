"""The experimental schematic: its file, its netlist, the board it is laid out as, and that
the engine solves that board the same way it solves a real one."""

import math

import pytest

from kipi_si.schematic import model as M
from kipi_si.schematic.build import SchematicError, build, line_impedance
from kipi_si.schematic.run import solve


def wire(s, a, ai, b, bi):
    pa, pb = M.pin_points(a)[ai], M.pin_points(b)[bi]
    s.wires.append(M.Wire([list(pa), list(pb)]))


def lengths(built):
    """Each net's copper length, mm, by (net, layer)."""
    out = {}
    for t in built.snap.tracks:
        out[(t.net, t.layer)] = out.get((t.net, t.layer), 0.0) + math.dist(t.start, t.end)
    return out


def single_ended(layer_hop=True, l1=10.0, l2=20.0):
    """TX1 → TL1 (microstrip) → [V1 → TL2 (stripline on In2.Cu) → V2] → RX1, DDR4 DQ."""
    s = M.Schematic(name="se")
    tx = s.new_part("tx", 0, 0, pins=1)
    tl1 = s.new_part("tline", 8, 0, l_mm=l1)
    chain = [tx, tl1]
    if layer_hop:
        v1 = s.new_part("via", 14, 0, from_layer="F.Cu", to_layer="In2.Cu")
        tl2 = s.new_part("tline", 20, 0, layer="In2.Cu", w_mm=0.2, l_mm=l2)
        v2 = s.new_part("via", 26, 0, from_layer="In2.Cu", to_layer="F.Cu")
        chain += [v1, tl2, v2]
    rx = s.new_part("rx", 34, 0, pins=1)
    chain.append(rx)
    for a, b in zip(chain, chain[1:]):
        wire(s, a, len(M.pin_points(a)) - 1 if a.kind != "tx" else 0, b, 0)
    s.channels = [M.ChannelSpec("DQ0", "ddr4_dq", "TX1", "RX1")]
    return s


# ------------------------------------------------------------------------ file

def test_round_trip(tmp_path):
    s = M.example()
    p = tmp_path / "x.kipi-sch.json"
    s.save(p)
    assert M.Schematic.load(p).to_dict() == s.to_dict()


def test_old_layout_files_are_refused_with_a_reason():
    with pytest.raises(ValueError, match="earlier layout-style"):
        M.Schematic.from_dict({"format": M.FORMAT, "version": 1})


# ------------------------------------------------------------------------ netlist

def test_example_netlist_has_no_open_pins():
    nl = M.netlist(M.example())
    assert nl.open_pins == [] and nl.dangling == []
    assert all(len(net) == 2 for net in nl.nets)


def test_a_wire_ending_on_another_wires_run_joins_it_with_a_dot():
    s = M.Schematic()
    a = s.new_part("r", 0, 0)
    b = s.new_part("r", 10, 0)
    c = s.new_part("r", 5, 6, rot=90)                 # pins at (5, 4) and (5, 8)
    s.wires = [M.Wire([[2, 0], [8, 0]]), M.Wire([[5, 4], [5, 0]])]
    nl = M.netlist(s)
    assert nl.net_of[(a.ref, 1)] == nl.net_of[(b.ref, 0)] == nl.net_of[(c.ref, 0)]
    assert (5.0, 0.0) in nl.junctions


def test_pins_on_the_same_point_join_without_a_wire():
    s = M.Schematic()
    a = s.new_part("r", 0, 0)
    b = s.new_part("c", 4, 0)                         # a's pin 2 and b's pin 1 at x = 2
    nl = M.netlist(s)
    assert nl.net_of[(a.ref, 1)] == nl.net_of[(b.ref, 0)]
    assert (a.ref, 0) in nl.open_pins


def test_moving_and_turning_a_part_keeps_its_wires_on_its_pins():
    s = M.example()
    s.move_parts({"C1": (15, -4)})
    s.rotate_part("C2")
    for w in s.wires:
        for a, b in zip(w.points, w.points[1:]):
            assert a[0] == b[0] or a[1] == b[1]       # still level or upright
    nl = M.netlist(s)
    assert nl.open_pins == [] and nl.dangling == []


# ------------------------------------------------------------------------ build

def test_example_lays_out_every_element_at_its_length():
    b = build(M.example())
    assert b.warnings == []
    assert b.nets == ["GND", "TX1_N", "TX1_N_S1", "TX1_P", "TX1_P_S1"]
    got = lengths(b)
    # CL1 is 8 mm before the capacitors; CL2 4 + CL4 6 on F.Cu, CL3 40 on In2.Cu after.
    for leg in "PN":
        assert got[(f"TX1_{leg}", 3)] == pytest.approx(8.0)
        assert got[(f"TX1_{leg}_S1", 3)] == pytest.approx(10.0)
        assert got[(f"TX1_{leg}_S1", 5)] == pytest.approx(40.0)
    ch = b.setup.si_channels[0]
    assert (ch.net, ch.partner, ch.driver_ref, ch.receiver_ref) == (
        "TX1_P", "TX1_N", "TX1", "RX1")


def test_coupled_lines_are_laid_out_at_their_spacing():
    b = build(M.example())
    # CL3: W 0.23, S 0.2 on In2.Cu: the legs' long runs are W + S apart, centre to centre.
    runs = {}
    for t in b.snap.tracks:
        if t.layer == 5 and abs(t.start[1] - t.end[1]) < 1e-9 and math.dist(t.start, t.end) > 5:
            runs[t.net] = t.start[1]
    assert abs(runs["TX1_P_S1"] - runs["TX1_N_S1"]) == pytest.approx(0.43)


def test_single_ended_stripline_with_vias():
    b = build(single_ended())
    assert b.nets == ["GND", "TX1"]
    assert b.warnings == []
    got = lengths(b)
    assert got[("TX1", 3)] == pytest.approx(10.0) and got[("TX1", 5)] == pytest.approx(20.0)
    assert len(b.snap.vias) == 2


def test_custom_follows_the_parts_single_ended_or_a_pair():
    s = single_ended(layer_hop=False)
    s.channels = [M.ChannelSpec("DQ0", "custom", "TX1", "RX1")]
    b = build(s)
    ch = b.setup.si_channels[0]
    assert ch.net == "TX1" and ch.partner == "" and ch.tdr_ref() == 50.0
    result = solve(b)["DQ0"]
    assert not isinstance(result, str), result

    pair = M.example()
    pair.channels[0].protocol = "custom"
    assert build(pair).setup.si_channels[0].partner      # P and N pins: a pair


def test_parts_joined_pin_to_pin_are_joined_by_copper():
    """TX1 → R1 → TL1 → R2 → RX1, the resistors' pins on the Tx's and Rx's: no line drawn
    between them, so a short stub joins each pair of pads and the channel solves."""
    s = M.Schematic()
    tx = s.new_part("tx", 0, 0, pins=1)
    r1 = s.new_part("r", 0, 0, value="10")
    r1.x += M.pin_points(tx)[0][0] - M.pin_points(r1)[0][0]
    tl = s.new_part("tline", 12, 0, l_mm=10.0)
    r2 = s.new_part("r", 24, 0, value="10")
    rx = s.new_part("rx", 0, 0, pins=1)
    rx.x += M.pin_points(r2)[1][0] - M.pin_points(rx)[0][0]
    rx.y += M.pin_points(r2)[1][1] - M.pin_points(rx)[0][1]
    wire(s, r1, 1, tl, 0)
    wire(s, tl, 1, r2, 0)
    s.channels = [M.ChannelSpec("SE", "custom", "TX1", "RX1")]
    b = build(s)
    stubs = [t for t in b.snap.tracks if math.dist(t.start, t.end) < 1]
    assert {t.net for t in stubs} == {"TX1", "TX1_S2"}
    result = solve(b)["SE"]
    assert not isinstance(result, str), result


def test_custom_needs_driver_and_receiver_alike():
    s = single_ended(layer_hop=False)
    s.part("RX1").params["pins"] = 2
    s.channels = [M.ChannelSpec("DQ0", "custom", "TX1", "RX1")]
    with pytest.raises(SchematicError, match="both differential or both single-ended"):
        build(s)


def test_mismatched_legs_fold_into_a_serpentine_and_keep_their_lengths():
    s = M.Schematic()
    tx = s.new_part("tx", 0, 0)
    tp = s.new_part("tline", 8, -1, l_mm=14.0)        # the P leg 4 mm longer
    tn = s.new_part("tline", 8, 1, l_mm=10.0)
    cl = s.new_part("cline", 16, 0, l_mm=10.0)
    rx = s.new_part("rx", 24, 0)
    wire(s, tx, 0, tp, 0)
    wire(s, tx, 1, tn, 0)
    wire(s, tp, 1, cl, 0)
    wire(s, tn, 1, cl, 1)
    wire(s, cl, 2, rx, 0)
    wire(s, cl, 3, rx, 1)
    s.channels = [M.ChannelSpec("pair", "pcie3", "TX1", "RX1")]
    b = build(s)
    got = lengths(b)
    assert got[("TX1_P", 3)] == pytest.approx(24.0)
    assert got[("TX1_N", 3)] == pytest.approx(20.0)
    # Both legs reach the coupled line at the same x: it starts where they run W + S apart.
    starts = sorted(t.start[0] for t in b.snap.tracks
                    if abs(abs(t.start[1]) - 0.225) < 1e-6 and abs(t.end[1] - t.start[1]) < 1e-9
                    and math.dist(t.start, t.end) > 5)
    assert starts[0] == pytest.approx(starts[1])


@pytest.mark.parametrize("edit, text", [
    (lambda s: s.part("TL2").params.update(layer="B.Cu"), "GND plane"),
    (lambda s: s.part("TL2").params.update(layer="In5.Cu"), "stackup does not have"),
    (lambda s: s.part("V1").params.update(to_layer="F.Cu"), "to itself"),
    (lambda s: s.part("TL2").params.update(layer="F.Cu"), "put a via between"),
    (lambda s: s.channels.append(M.ChannelSpec("bad", "ddr4_dq", "RX1", "TX1")),
     "is not a driver"),
])
def test_bad_schematics_say_why(edit, text):
    s = single_ended()
    edit(s)
    with pytest.raises(SchematicError, match=text):
        build(s)


def test_a_series_part_needs_its_letter_and_a_number():
    s = M.example()
    s.part("C1").ref = "Cac"
    with pytest.raises(SchematicError, match="C and a number"):
        build(s)


def test_a_branch_is_refused():
    s = single_ended(layer_hop=False)
    extra = s.new_part("tline", 8, 6, rot=90)
    s.wires.append(M.Wire([[11.0, 0.0], [11.0, 3.0], list(M.pin_points(extra)[0])]))
    with pytest.raises(SchematicError, match="branches"):
        build(s)


def test_an_open_path_is_refused():
    s = single_ended(layer_hop=False)
    s.wires.pop()
    with pytest.raises(SchematicError, match="joins nothing"):
        build(s)


def test_crossed_pair_is_refused():
    s = M.example()
    s.wires = s.wires[:-2]                       # CL4 → RX1, rewired crossed
    s.move_parts({"RX1": (70.0, 0.0)})           # pins at (67, -1) and (67, 1)
    s.wires += [M.Wire([[53, -1], [55, -1], [55, 3], [60, 3], [60, 1], [67, 1]]),
                M.Wire([[53, 1], [57, 1], [57, -1], [67, -1]])]
    with pytest.raises(SchematicError, match="cross"):
        build(s)


def test_differential_interface_needs_two_pin_parts():
    s = single_ended()
    s.channels[0].protocol = "pcie3"
    with pytest.raises(SchematicError, match="differential"):
        build(s)


def test_parts_off_every_channel_are_named():
    s = single_ended()
    s.new_part("r", 50, 50)
    assert any("R1" in w for w in build(s).warnings)


def test_receiver_termination_reaches_the_channel():
    s = M.example()
    s.part("RX1").params["r_term_ohm"] = 50.0
    assert build(s).setup.si_channels[0].r_term_ohm == 50.0
    assert build(M.example()).setup.si_channels[0].r_term_ohm is None


# ------------------------------------------------------------------------ solving

def test_example_solves_on_target():
    r = solve(build(M.example()))["PCIe Gen 3 link"]
    assert not isinstance(r, str)
    assert r.z_ref == 85.0
    imp = next(c for c in r.checks if c.check == "impedance")
    assert imp.status in ("PASS", "WARN")       # only the fan-outs to the pads are off


def test_tdr_reference_is_the_interface_target_unless_overridden():
    s = M.example()
    s.channels[0].tdr_ref_ohm = 100.0
    assert solve(build(s))["PCIe Gen 3 link"].z_ref == 100.0


def test_line_calculator_matches_the_channel():
    s = M.example()
    z0, zd = line_impedance(s, s.part("CL1"))
    assert zd == pytest.approx(86.5, abs=2.0)
    z0, zd = line_impedance(s, M.Part("TL9", "tline", 0, 0, params=dict(M.DEFAULTS["tline"])))
    assert zd is None and 40 < z0 < 60


# ------------------------------------------------------------------------ editor

def test_editor_draws_places_and_undoes():
    pytest.importorskip("qtpy")
    from qtpy.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from kipi_si.schematic.gui import SchematicWindow

    win = SchematicWindow(M.example())
    c = win.canvas
    n = len(win.sch.parts)
    c.set_mode("via")
    c._place(70.0, 0.0)
    assert len(win.sch.parts) == n + 1
    c.undo()
    assert len(win.sch.parts) == n
    c.redo()
    assert len(win.sch.parts) == n + 1
    built = win.check()
    assert built is not None and "V5" in " ".join(built.warnings)
    win.close()


def test_new_channels_line_up_beside_the_stackup():
    s = M.example()
    sx, sy = s.subst_pos
    first = s.new_channel()
    second = s.new_channel()
    assert first.y == second.y == sy and sx < first.x < second.x
    for a in s.channels:                            # no block covers another
        for b in s.channels:
            if a is not b:
                assert abs(a.x - b.x) >= 13 or abs(a.y - b.y) >= 7.2
    assert first.driver == "TX1" and first.protocol == "pcie3"


def test_editor_copies_pastes_and_adds_channels():
    pytest.importorskip("qtpy")
    from qtpy.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from kipi_si.schematic.gui import SchematicWindow

    win = SchematicWindow(M.example())
    c = win.canvas
    n_parts, n_wires = len(win.sch.parts), len(win.sch.wires)
    c.select_key(("part", "TX1"))
    c._sel_keys = [("part", p.ref) for p in win.sch.parts]   # all of it
    assert c.copy_selected()
    c.paste(at=(0.0, 60.0))
    assert len(win.sch.parts) == 2 * n_parts
    assert len(win.sch.wires) == 2 * n_wires        # the wires between them came too
    refs = [p.ref for p in win.sch.parts]
    assert len(set(refs)) == len(refs)              # the copies have names of their own
    assert min(p.y for p in win.sch.parts[n_parts:]) == 60.0
    c.undo()
    assert len(win.sch.parts) == n_parts
    k = len(win.sch.channels)
    c.add_channel()
    assert len(win.sch.channels) == k + 1 and c.mode == "select"
    assert win.sch.channels[-1].y == win.sch.subst_pos[1]
    # The sheet reaches past the drawing, so the view can pan away from it.
    assert c.sceneRect().width() > 10 * c.scene_.itemsBoundingRect().width()
    win.close()


def test_editing_a_field_keeps_that_field():
    """Typing a value and Enter must not delete the field mid-signal (a segfault on a real
    display): the same part's form updates in place."""
    pytest.importorskip("qtpy")
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QApplication, QLineEdit
    app = QApplication.instance() or QApplication([])
    from kipi_si.schematic.gui import SchematicWindow

    win = SchematicWindow(M.example())
    win.canvas.select_key(("part", "TX1"))
    spin = win.props._inputs["c_pf"]
    gone = []
    spin.destroyed.connect(lambda *_: gone.append(True))
    spin.lineEdit().selectAll()
    QTest.keyClicks(spin, "0")
    QTest.keyClick(spin, Qt.Key_Return)
    app.processEvents()
    assert win.sch.part("TX1").params["c_pf"] == 0.0
    assert not gone and win.props._inputs["c_pf"] is spin
    name = win.props._inputs["ref"]
    assert isinstance(name, QLineEdit)
    name.setText("DRV")
    QTest.keyClick(name, Qt.Key_Return)
    app.processEvents()
    assert win.sch.part("DRV") is not None and win.props._inputs["ref"] is name
    assert win.sch.channels[0].driver == "DRV"
    win.close()


def test_tdr_reads_the_line_whatever_its_reference():
    """The TDR is referred to the interface's target, not the 50 Ω the S-parameters are
    solved at: an 85 Ω pair reads 85 Ω (not 73), a 50 Ω line under DDR4's 40 Ω reads 50."""
    import numpy as np

    s = M.Schematic()
    tx = s.new_part("tx", 0, 0)
    cl = s.new_part("cline", 8, 0, w_mm=0.3, s_mm=0.15, l_mm=100.0)
    rx = s.new_part("rx", 16, 0)
    for a, ai, b, bi in ((tx, 0, cl, 0), (tx, 1, cl, 1), (cl, 2, rx, 0), (cl, 3, rx, 1)):
        wire(s, a, ai, b, bi)
    s.channels = [M.ChannelSpec("pair", "pcie3", "TX1", "RX1")]
    _, zd = line_impedance(s, cl)
    r = solve(build(s))["pair"]
    t = r.tdr_t * 1e12
    mid = r.tdr_z[(t > 200) & (t < 800)]           # the line, well past the launch
    assert r.z_ref == 85.0
    assert np.allclose(mid, zd, atol=2.0)

    s = single_ended(layer_hop=False, l1=100.0)
    z0, _ = line_impedance(s, s.part("TL1"))
    r = solve(build(s))["DQ0"]
    t = r.tdr_t * 1e12
    assert r.z_ref == 40.0
    assert np.allclose(r.tdr_z[(t > 200) & (t < 800)], z0, atol=2.0)


def _loaded_line(rx_params=None, mid_c=None, end_r=None, l_mm=50.0):
    """TX1 (50 Ω) → TL1 → TL2 (50 Ω lines) → RX1, Custom; a capacitor to GND between
    the lines, a resistor to GND on the Rx's pin, if asked."""
    s = M.Schematic()
    tx = s.new_part("tx", 0, 0, pins=1, r_out_ohm=50.0, c_pf=0.0)
    t1 = s.new_part("tline", 8, 0, l_mm=l_mm / 2, w_mm=0.35)
    t2 = s.new_part("tline", 16, 0, l_mm=l_mm / 2, w_mm=0.35)
    rx = s.new_part("rx", 24, 0, pins=1, c_pf=0.0, **(rx_params or {}))
    wire(s, tx, 0, t1, 0)
    wire(s, t1, 1, t2, 0)
    wire(s, t2, 1, rx, 0)
    for kind, at, value in (("csh", M.pin_points(t1)[1], mid_c),
                            ("rsh", M.pin_points(rx)[0], end_r)):
        if value:
            s.new_part(kind, at[0], at[1] + 2, value=value)     # its pin on ``at``
    s.channels = [M.ChannelSpec("SE", "custom", "TX1", "RX1")]
    return s


def _tdr_after_the_end(s):
    import numpy as np
    r = solve(build(s))["SE"]
    assert not isinstance(r, str), r
    t, z = r.tdr_t, r.tdr_z
    return r, float(np.median(z[(t > 3 * r.delay_s) & (t < 6 * r.delay_s)]))


def test_the_tdr_sees_the_receivers_load():
    """Past the far end the TDR reads what the Rx is: its termination, or open."""
    r, end = _tdr_after_the_end(_loaded_line({"r_term_ohm": 50.0}))
    assert end == pytest.approx(50.0, abs=3.0)
    r, end = _tdr_after_the_end(_loaded_line({"r_term_ohm": 10.0}))
    assert end == pytest.approx(10.0, abs=2.0)
    r, end = _tdr_after_the_end(_loaded_line({"open": True}))
    assert end > 1000 and r.channel.rx_term() is None
    assert build(_loaded_line({"open": True})).setup.si_channels[0].rx_term() is None


def test_a_resistor_to_gnd_terminates_an_open_line():
    s = _loaded_line({"open": True}, end_r="50")
    b = build(s)
    pads = {p.id: p.net for p in b.snap.pads if p.footprint == "R1"}
    assert pads == {"R1.1": "TX1", "R1.2": "GND"}
    _r, end = _tdr_after_the_end(s)
    assert end == pytest.approx(50.0, abs=3.0)


def test_a_capacitor_to_gnd_dips_the_tdr_where_it_is():
    import numpy as np
    plain, _ = _tdr_after_the_end(_loaded_line({"r_term_ohm": 50.0}))
    r, _ = _tdr_after_the_end(_loaded_line({"r_term_ohm": 50.0}, mid_c="2p"))
    t = r.tdr_t
    half = (t > 0.6 * r.delay_s) & (t < 1.4 * r.delay_s)     # half way, there and back
    assert r.tdr_z[half].min() < 35 and plain.tdr_z[half].min() > 45
    assert np.median(r.tdr_z[(t > 0.2 * r.delay_s) & (t < 0.6 * r.delay_s)]) > 45


def test_shunt_parts_on_both_legs_of_a_pair():
    s = M.example()
    rx = s.part("RX1")
    p, n = M.pin_points(rx)
    s.new_part("rsh", p[0], p[1] + 2, value="50")
    s.new_part("rsh", n[0], n[1] - 2, rot=180, value="50")
    b = build(s)
    assert {f.reference for f in b.snap.footprints} >= {"R1", "R2"}
    assert not isinstance(solve(b)["PCIe Gen 3 link"], str)


def test_a_shunt_part_needs_its_letter_and_a_value():
    s = _loaded_line(end_r="50")
    s.part("R1").ref = "T1"
    with pytest.raises(SchematicError, match="shunt resistor's name is R"):
        build(s)
    s = _loaded_line(end_r="fifty")
    with pytest.raises(SchematicError, match="not a number"):
        build(s)


def test_receiver_open_box_and_shunt_tools_in_the_editor():
    pytest.importorskip("qtpy")
    from qtpy.QtWidgets import QApplication, QCheckBox
    QApplication.instance() or QApplication([])
    from kipi_si.schematic.gui import SchematicWindow
    win = SchematicWindow(_loaded_line())
    assert {"rsh", "csh", "lsh"} <= set(win._mode_actions)
    win.canvas.select_key(("part", "RX1"))
    box = win.props._inputs["open"]
    assert isinstance(box, QCheckBox) and not box.isChecked()
    box.setChecked(True)
    assert win.sch.part("RX1").params["open"] is True
    win.close()


def test_die_waveforms_have_the_interfaces_edge_and_the_pairs_delay():
    """The driver's edge at the die is the interface's 20–80 % rise, and a pair's delay is
    the differential signal's (as its waveform and Sdd21 show), not a single leg's."""
    import numpy as np

    # A matched 85 Ω pair with no pad capacitance: nothing but the driver shapes its edge.
    s = M.Schematic()
    tx = s.new_part("tx", 0, 0, vcc_v=1.2, r_out_ohm=42.5, c_pf=0.0)
    cl = s.new_part("cline", 8, 0, w_mm=0.3, s_mm=0.15, l_mm=20.0)
    rx = s.new_part("rx", 16, 0, c_pf=0.0)
    for a, ai, b, bi in ((tx, 0, cl, 0), (tx, 1, cl, 1), (cl, 2, rx, 0), (cl, 3, rx, 1)):
        wire(s, a, ai, b, bi)
    s.channels = [M.ChannelSpec("pair", "pcie3", "TX1", "RX1")]
    r = solve(build(s))["pair"]
    t, v = r.waves.t, r.waves.v["TX diff"]
    lo, hi = v.min(), v.max()

    def up(level):                       # the first rising crossing of ``level``
        i = np.flatnonzero((v[:-1] < level) & (v[1:] >= level))[0]
        return t[i] + (level - v[i]) * (t[i + 1] - t[i]) / (v[i + 1] - v[i])
    rise = up(lo + 0.8 * (hi - lo)) - up(lo + 0.2 * (hi - lo))
    assert rise == pytest.approx(r.channel.value("rise_s"), rel=0.05)
    f = r.freqs
    gd = -np.gradient(np.unwrap(np.angle(r.mm[:, 1, 0])), 2 * np.pi * f)
    sdd21 = np.median(gd[(f > 0.5e9) & (f < 4e9)])
    assert r.delay_s == pytest.approx(sdd21, rel=0.05)


# ------------------------------------------------------------------------ layout editing

def _p_leg_track(c, channels):
    from kipi_si.schematic import layout as L
    nets = set(L.legs(c, channels)[0].nets)
    return max((t for t in c.tracks if t.net in nets), key=L.track_length)


def test_dragging_a_track_lengthens_its_leg_and_is_saved(tmp_path):
    from kipi_si.schematic import layout as L
    sch = M.example()
    b = build(sch)
    c = L.from_snapshot(b.snap)
    assert not c.edited
    p0, n0 = (leg.length_mm for leg in L.legs(c, b.setup.si_channels))
    assert p0 == pytest.approx(n0)
    L.move_track(c, _p_leg_track(c, b.setup.si_channels), 0.0, -1.0)
    p1, n1 = (leg.length_mm for leg in L.legs(c, b.setup.si_channels))
    assert p1 == pytest.approx(p0 + 2.0) and n1 == pytest.approx(n0)   # a 1 mm bump
    assert c.edited and L.fingerprint(c) != c.base
    assert not L.opens(c, b.setup.si_channels)
    # Saved with the schematic, read back the same.
    sch.layout = L.to_dict(c)
    path = tmp_path / f"s{M.EXTENSION}"
    sch.save(path)
    back = L.from_dict(M.Schematic.load(path).layout)
    assert L.fingerprint(back) == L.fingerprint(c) and back.base == c.base and back.edited


def test_a_moved_via_takes_its_antipad_and_an_open_is_caught():
    from kipi_si.schematic import layout as L
    b = build(M.example())
    c = L.from_snapshot(b.snap)
    v = c.vias[0]
    L.move_via(c, v, (v.position[0] + 0.7, v.position[1]))
    snap = L.apply(b, c).snap
    holes = [h for z in snap.zones for polys in z.filled.values() for p in polys
             for h in p.holes]
    centres = [(sum(q[0] for q in h) / len(h), sum(q[1] for q in h) / len(h)) for h in holes]
    assert any(abs(x - v.position[0]) < 1e-6 and abs(y - v.position[1]) < 1e-6
               for x, y in centres)
    assert not L.opens(c, b.setup.si_channels)      # its tracks followed it
    L.delete(c, [_p_leg_track(c, b.setup.si_channels)])
    gone = L.opens(c, b.setup.si_channels)
    assert len(gone) == 1 and " P:" in gone[0]


def test_settings_in_the_schematic_reach_the_solver():
    sch = M.example()
    sch.si["segment_mm"] = 0.5
    assert build(sch).setup.si.segment_mm == 0.5
    assert M.Schematic.from_dict(sch.to_dict()).si == {"segment_mm": 0.5}


def test_an_edited_layout_is_what_is_solved():
    """The P leg made 1.5 mm longer in the layout shows as skew when solved."""
    from kipi_si.schematic import layout as L
    b = build(M.example())
    c = L.from_snapshot(b.snap)
    t = _p_leg_track(c, b.setup.si_channels)
    x = (t.start[0] + t.end[0]) / 2
    L.split_track(c, t, (x, t.start[1]))
    piece = next(u for u in c.tracks if u.start[0] == pytest.approx(x) and u.net == t.net)
    L.split_track(c, piece, (x + 1.0, t.start[1]))      # a 1 mm piece, pulled out 0.6 mm
    L.move_track(c, piece, 0.0, -0.6)
    p, n = (leg.length_mm for leg in L.legs(c, b.setup.si_channels))
    assert p - n == pytest.approx(1.2)
    r = solve(L.apply(b, c))["PCIe Gen 3 link"]
    per_mm = r.delay_s / r.length_mm
    assert r.skew_s == pytest.approx((p - n) * per_mm, rel=0.05) and r.skew_s > 3e-12


def _window():
    pytest.importorskip("qtpy")
    from qtpy.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from kipi_si.schematic.gui import SchematicWindow
    win = SchematicWindow(M.example())
    win.show()
    app.processEvents()
    return app, win


def test_window_tabs_and_the_layout_drag():
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    from kipi_si.schematic import layout as L
    app, win = _window()
    tabs = [win.views.tabText(i) for i in range(win.views.count())]
    assert tabs == ["Schematic", "Layout", "Results"]
    assert "Settings" in [win.setup_tabs.tabText(i) for i in range(win.setup_tabs.count())]
    win.views.setCurrentWidget(win.layout_ed)
    app.processEvents()
    ed, cv = win.layout_ed, win.layout_ed.canvas
    assert ed.copper is not None and ed.tbl_legs.rowCount() == 2
    assert not win._mode_actions["via"].isEnabled()     # V is the layout's while it shows
    t = _p_leg_track(cv.copper, ed.channels)
    mid = ((t.start[0] + t.end[0]) / 2, (t.start[1] + t.end[1]) / 2)
    a, b = cv.mapFromScene(*mid), cv.mapFromScene(mid[0], mid[1] - 1.0)
    vp = cv.viewport()
    QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, a)
    for k in range(1, 5):
        QTest.mouseMove(vp, a + (b - a) * k / 4)
    QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, b)
    app.processEvents()
    p, n = (leg.length_mm for leg in L.legs(cv.copper, ed.channels))
    assert p > n + 0.5 and win.sch.layout is not None and win.dirty
    win.undo()                                           # the Layout tab's own Undo
    p, n = (leg.length_mm for leg in L.legs(cv.copper, ed.channels))
    assert p == pytest.approx(n)
    win.close()


def test_a_schematic_edit_after_a_layout_edit_asks():
    from kipi_si.schematic import layout as L
    app, win = _window()
    win.check()
    cv = win.layout_ed.canvas
    before = cv.copper.copy()
    L.move_track(cv.copper, _p_leg_track(cv.copper, win.layout_ed.channels), 0.0, -1.0)
    cv.commit(before)
    edited = L.fingerprint(cv.copper)
    win.sch.part("CL3").params["l_mm"] = 30.0           # new geometry from the schematic
    asked = []
    win.ask_layout_choice = lambda: asked.append(1) or "keep"
    assert win.check() is not None and asked
    assert L.fingerprint(win.layout_ed.copper) == edited
    assert win.check() is not None and len(asked) == 1  # kept: not asked again
    win.sch.part("CL3").params["l_mm"] = 20.0
    win.ask_layout_choice = lambda: "rebuild"
    win.check()
    assert not win.layout_ed.copper.edited and win.sch.layout is None
    win.layout_ed.canvas.undo()                          # the rebuild can be undone
    assert win.layout_ed.copper.edited
    win.close()


@pytest.mark.parametrize("make", [
    lambda: _loaded_line({"open": True}, mid_c="2p", end_r="50"),
    M.example,
])
def test_part_text_clears_other_parts_and_their_text(make):
    """A part's text, unless moved by hand, goes where it covers no other part's symbol
    or text: a resistor to GND on the Rx's pin does not write over the Rx's text."""
    pytest.importorskip("qtpy")
    from qtpy.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from kipi_si.schematic.gui import PartItem, SchematicWindow
    win = SchematicWindow(make())
    items = [it for it in win.canvas.scene_.items() if isinstance(it, PartItem)]
    # The text itself, inside its box's 0.1 margin.
    labels = {it.part.ref: it.label.sceneBoundingRect().adjusted(0.1, 0.1, -0.1, 0)
              for it in items}
    bodies = {it.part.ref: it.mapRectToScene(it.body) for it in items}
    for ref, box in labels.items():
        for other in labels:
            if other != ref:
                assert not box.intersects(labels[other]), (ref, other)
                assert not box.intersects(bodies[other]), (ref, other)
    win.close()


def test_tdr_span_setting_and_zoom_toolbar():
    """The TDR's time axis: the line and its far end by default; as far as the setting
    says (redrawn as it changes, no new solve), at most the record; and the plot has
    matplotlib's zoom and pan toolbar."""
    pytest.importorskip("qtpy")
    from qtpy.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from kipi_si.schematic.gui import SchematicWindow
    s = _loaded_line({"r_term_ohm": 50.0})
    r = solve(build(s))["SE"]
    win = SchematicWindow(s)
    plots = win.plots
    assert plots.toolbar is not None
    plots.set_view("tdr")
    plots.set_result(r)
    auto = plots.ax.get_xlim()[1]
    assert auto == pytest.approx((2.5 * r.delay_s + 4 * r.channel.value("rise_s")) * 1e12,
                                 rel=0.05)
    spin = win.settings._inputs["tdr_span_s"][0]
    spin.setValue(3000)                             # ps
    assert win.sch.si["tdr_span_s"] == pytest.approx(3000e-12)
    assert plots.ax.get_xlim()[1] == pytest.approx(3000, rel=0.01)
    spin.setValue(1e6)                              # past the record: all of it
    assert plots.ax.get_xlim()[1] == pytest.approx(r.tdr_t[-1] * 1e12, rel=0.01)
    spin.setValue(0)                                # automatic again
    assert "tdr_span_s" not in win.sch.si
    assert plots.ax.get_xlim()[1] == pytest.approx(auto)
    win.close()
