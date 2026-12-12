"""CDC rule checks.

Each rule is a small function ``check_<rule>(...) -> list[Violation]``
operating on the netlist + the list of crossings (already filtered to
asynchronous pairs by the caller). Adding a rule is intentionally a
self-contained edit: register the function in :data:`RULES` and you're
done.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import TYPE_CHECKING, Callable, Iterable, Literal, Mapping, Sequence

from rtl_buddy_cdc.domain import (
    ClockCombine,
    Crossing,
    _GATE_TYPES,
    _lane_targets,
    bit_clock_resolver,
    boundary_clock_sinks,
    clock_root_resolver,
    clock_network_events,
    find_clock_combines,
    find_scan_mode_flops,
    flop_domain_resolver,
    root_port_name,
)
from rtl_buddy_cdc.cells import MUX2_TYPES, MUX_PINS, parse_gate_storage_cell
from rtl_buddy_cdc.flops import (
    Flop,
    find_flops,
    flop_async_controls,
    flop_clk_polarity,
    flop_enable_pin,
    flop_reset,
    flop_reset_bits,
    is_ff_cell,
    is_latch_cell,
)
from rtl_buddy_cdc.gate_eval import cone_tables
from rtl_buddy_cdc.memory import MemPort, find_memories
from rtl_buddy_cdc.regfile import element_netnames
from rtl_buddy_cdc.netlist import (
    Bit,
    Cell,
    DriverFacts,
    Module,
    Port,
    PinFacts,
    ResetPinFact,
)
from rtl_buddy_cdc.primitives import (
    is_sync_primitive,
    is_xpm_primitive,
    normalise_type as normalise_primitive_type,
    parse_param_int,
    sync_depths as primitive_sync_depths,
)
from rtl_buddy_cdc.regroup import ORPHAN_ATTR, REGROUPED_ATTR
from rtl_buddy_cdc.pulse import classify_d_pin_shape, classify_toggle_d_pin
from rtl_buddy_cdc.reset_domain import (
    MAX_RESET_MUXES,
    bit_reader_count,
    sync_reset_lanes,
)
from rtl_buddy_cdc.reset_hints import ResetHints
from rtl_buddy_cdc.sdc import UNCONSTRAINED_SENTINEL, ClockSpec, PortTyping

if TYPE_CHECKING:
    from rtl_buddy_cdc.reset_domain import AsyncControl, ResetDomain, ResetSyncChain


@dataclass(frozen=True)
class Violation:
    rule_id: str
    severity: str  # "error" | "warning" | "info"
    message: str
    # Most rules attach the data crossing they fired on; rules that
    # operate on a different shape (e.g. reset crossings) leave it None.
    crossing: Crossing | None = None
    # The single cell most directly responsible — used by structured
    # reporters (JSON/SARIF) to surface a source location via the
    # cell's ``attributes["src"]`` field. Falls back to the crossing's
    # dst flop if not set.
    cell_name: str | None = None
    # Hierarchical instance path the offending cell lives in, derived
    # from ``cell_name`` by ``reporter._instance_path`` at the CLI
    # boundary. ``()`` means the cell is at the top instance (the
    # common case on flat IP-block fixtures) and is also the safe
    # default for rules that construct ``Violation`` directly — the
    # resolver only runs in ``cli._analyze_and_report``, not in the
    # rule pack. Reporters consume this in phase 2/3/4 of #46 to
    # group findings by instance.
    instance_path: tuple[str, ...] = ()


# ``ctx`` is keyword-only on every rule; using ``Callable[..., ...]`` because
# typing.Callable can't express a kw-only argument without a Protocol.
RuleFn = Callable[..., list[Violation]]


# --- shared rule context ----------------------------------------------------


@dataclass(frozen=True)
class BoundarySource:
    """An abstracted block's output pin, as a source the parent sees.

    In a flat run the registers behind the pin are flops of the design;
    abstracted, the pin is where the parent's backward walks stop. A
    walk that reaches one learns what it would have learned from those
    flops (rtl-buddy-cdc#405): the clock that launches it, and, from a
    greybox body, the comb cells between the launching register and the
    pin and the transparent latch driving it, if any.
    """

    label: str  # "<instance>.<port>"
    clock: str | None  # launch clock; None = not one known clock
    width: int  # bits on the pin
    comb_hops: int | None = None
    latch: tuple[str, str] | None = None
    driver: DriverFacts | None = None
    launchers: tuple[str, ...] = ()  # instance-qualified
    # The parent bits feeding the block's input pins that reach this
    # output combinationally (rtl-buddy-cdc#408).
    feedthrough: tuple[Bit, ...] = ()
    # rtl-buddy-cdc#411: the asynchronous memory reads behind the pin
    # whose CDC-026 verdict the parent owns (:class:`BoundaryMemRead`).
    mem_reads: tuple["BoundaryMemRead", ...] = ()
    # rtl-buddy-cdc#411: for a bodyless stub's output, the stub's module
    # name; the parent bits on every data input pin when its paths are
    # undeclared — what a stub *might* pass through, which the checked
    # walks leave out and :func:`stub_assumptions` replays (the declared
    # ``// rbcdc: stub … feedthrough=`` pins are in ``feedthrough``); and
    # the input pins a ``hold=`` declaration names (``None``: undeclared).
    stub: str | None = None
    assumed_feedthrough: tuple[Bit, ...] = ()
    stub_hold: tuple[str, ...] | None = None


@dataclass(frozen=True)
class StubAssumption:
    """An undeclared reading of a bodyless stub that decided a verdict
    (rtl-buddy-cdc#411) — advisory, never a finding.

    A stub declares nothing, so the parent reads it the way that does not
    flood a well-formed design: no combinational path through it, and its
    payload held when an acknowledge from the destination enters it. Each
    time that reading is what keeps ``rule_id`` quiet, the report says so
    here, with what the rule would report otherwise (``message``) and the
    ``// rbcdc: stub`` pragma that settles it.
    """

    rule_id: str
    instance: str
    module: str
    port: str
    message: str


@dataclass(frozen=True)
class BoundaryMemRead:
    """A memory inside an abstracted block read asynchronously out
    through an output pin, in the parent's terms (rtl-buddy-cdc#411):
    :class:`~rtl_buddy_cdc.netlist.MemReadFact` with the memory and read
    port named by instance, and the address / enable pins replaced by
    the parent bits on them."""

    instance: str
    memory: str  # "<instance>.<memory>"
    read_port: str  # "<instance>.<read port endpoint>"
    write_clocks: tuple[str, ...]
    addr_bits: tuple[Bit, ...]
    read_clocks: tuple[str, ...] = ()  # judged by the body (MemReadFact)


@dataclass(frozen=True)
class _RuleContext:
    """Structural views every rule wants. Computed once in :func:`run_all`
    and threaded into each ``check_cdc_NNN`` via the keyword-only
    ``ctx=`` argument; rules called standalone (a test invoking
    ``check_cdc_002`` directly) lazy-build their own context.

    The cache exists because the rule pack used to recompute these
    views per-rule. ``assign_domains`` ran 7×, ``find_flops`` ran
    transitively many more times, and ``_sync_chain_depth``'s inner
    loop called ``find_flops`` every chain-extension step (O(N) per
    step). On a 90-flop block the overhead is invisible; the moment
    rule fan-out crosses a few hundred flops it dominates.
    """

    module: Module
    clock_spec: ClockSpec | None
    flops: tuple[Flop, ...]
    # Flops keyed by their full ``D`` bit tuple. Lets
    # :func:`_is_multibit_sync_first_stage` find the next stage of a
    # lane-aligned chain in O(1) instead of rescanning every cell once per
    # crossing.
    flops_by_d: dict[tuple[Bit, ...], tuple[Flop, ...]]
    # Per-flop clock domain: exactly the name ``find_crossings`` gives
    # the flop (same pin clocks, case constants, leg choice and canonical
    # normalisation — ``ClockSpec.clock_root_inputs()``), so a rule
    # comparing ``domains[f]`` with a crossing's ``src_clock`` /
    # ``dst_clock`` compares like with like (rtl-buddy-cdc#358).
    domains: dict[str, str | None]
    # The same walk's *raw* root, before ``clock_for_port`` renames it:
    # the top-level port (or generated clock, or undeclared internal
    # net) the trace stopped at. Only CDC-021 reads it, to name an
    # undeclared clock port the normalisation turns into the
    # ``<unconstrained>`` sentinel.
    clock_roots: dict[str, str | None]
    bit_drivers: dict[Bit, tuple[str, str, int]]
    # Forward index: maps each bit to every (cell_name, input_port_name,
    # index) consuming it. Symmetric to ``bit_drivers``. Used by
    # :func:`_forward_reachable_flops` for downstream-cone walks (e.g.
    # the CDC-005 reconvergence filter). Built once per ``run_all``.
    bit_consumers: dict[Bit, tuple[tuple[str, str, int], ...]]
    reader_counts: dict[Bit, int]
    user_syncs: frozenset[str]
    user_grays: frozenset[str]
    user_statics: frozenset[str]
    # Flops tagged ``(* cdc_handshake *)`` — participants in a sanctioned
    # four-phase req/ack vector-CDC primitive. Suppresses CDC-001 / 013 /
    # 014 / 020 on the crossing keyed at the tagged flop (issue #247).
    user_handshakes: frozenset[str]
    # Bits belonging to nets tagged with
    # :data:`USER_GLITCHLESS_CLOCK_MUX_ATTRS`. Consulted by CDC-010
    # to suppress on a hand-built glitchless-clock-mux select wire.
    user_glitchless_mux_bits: frozenset[Bit]
    # Reverse index used by ``_sync_chain_depth``: for every flop whose
    # ``D`` is exactly one bit wide, map that bit to the flop. The
    # chain walker previously did ``for f in find_flops(module):`` per
    # step; this turns each step into an O(1) lookup.
    d_bit_to_single_bit_flop: dict[Bit, Flop]
    # Companion index for the same walk (#304): for every 1-bit flop
    # whose ``D`` is the output of a constant-leg synchronous-reset
    # ``$mux`` (the un-folded ``if (rst) q <= 1'b0; else q <= d;`` the
    # yosys frontend leaves after ``proc``), map the mux's *data-leg*
    # bit to the flop. Lets the chain extend through the reset mux
    # exactly as it would through the ``$sdff`` slang emits instead.
    srst_mux_data_bit_to_single_bit_flop: dict[Bit, Flop]
    # Reset-side user input (SV attributes + optional ``--reset-hints``
    # YAML overlay), merged once at context-build time so the RDC rules
    # consult ``ctx.reset_sync_flop_names`` / ``ctx.reset_polarity_overrides``
    # instead of re-walking ``module.netnames`` per rule. Hints win on
    # disagreement with SV attributes — see :mod:`rtl_buddy_cdc.reset_hints`.
    reset_sync_flop_names: frozenset[str]
    reset_polarity_overrides: dict[str, Literal["high", "low"]]
    # Module names of auto-abstracted single-clock boundary cells
    # (#256). A boundary instance is an opaque summarised subtree — its
    # internals aren't in the flattened netlist, so structural rules
    # that walk cell pins (notably CDC-008's clock-used-as-data) must
    # treat the instance as exempt: a clock entering its clock pin is
    # legitimate distribution into the subtree, not a wiring bug, and
    # firing on it would diverge from the un-abstracted (flattened)
    # result the abstraction must preserve.
    boundary_modules: frozenset[str] = frozenset()
    # Module names of *all* first-class blackbox boundary cells (#255),
    # the superset of ``boundary_modules``. A blackbox the summariser
    # *declined* to auto-abstract (foreign-domain data input, not
    # provably single-clock) is still an opaque boundary instance: its
    # internals are absent from the flattened netlist, so a clock on its
    # clock pin is distribution into the subtree, not a wiring bug. We
    # exempt these from CDC-008 too — otherwise a user who legitimately
    # blackboxes a clocked subtree gets a spurious clock-as-data finding
    # on the boundary instance even though abstraction was declined (a
    # finding the un-blackboxed flattened design never reports). See
    # rtl-buddy-cdc#257 review.
    blackbox_modules: frozenset[str] = frozenset()
    # Per-instance clock-pin port names for blackbox boundary cells
    # (FIX 4, soundness audit of #259). Maps instance (cell) name to the
    # set of its port names determined to be CLOCK pins (traced, not just
    # name-allow-listed). CDC-008 exempts only those pins on a blackbox
    # instance — a clock wired into a genuine DATA input of the blackbox
    # still fires clock-as-data. When an instance is absent / empty here,
    # CDC-008 falls back to the per-type ``boundary_modules`` /
    # ``blackbox_modules`` whole-instance exemption (e.g. legacy callers
    # that don't supply the map).
    boundary_clock_pins: dict[str, frozenset[str]] = field(default_factory=dict)
    # The same pins as named clock sinks, ``"u_ip.clk" -> bit``
    # (:func:`~rtl_buddy_cdc.domain.boundary_clock_sinks`), and the raw
    # clock root of each by the walk ``clock_roots`` takes. In the
    # flattened design these bits are the ``CLK`` of the flops inside the
    # instance; abstracted, every view seeded from flop clocks — CDC-021's
    # roots, the clock network CDC-008 / CDC-010 read — is seeded from
    # them too, or it loses what the instance's flops contributed
    # (rtl-buddy-cdc#402).
    boundary_clock_sinks: dict[str, Bit] = field(default_factory=dict)
    boundary_clock_roots: dict[str, str | None] = field(default_factory=dict)
    # Proven synchroniser depth behind a *boundary* virtual sink (#261).
    # Keyed by the synthetic sink's cell name (``<instance>.<port>``), the
    # value is the chain depth the compositional per-module pass measured
    # INSIDE the abstracted block. A virtual sink has no ``Q``, so
    # ``_sync_chain_depth`` can only ever answer 1 for it — which is why an
    # abstracted single-bit input used to over-report CDC-001 unconditionally
    # (§4.9's "presently inert ``synchronised``"). With the internal depth
    # published here, CDC-001 / CDC-002 / CDC-005 behave at the boundary
    # exactly as they would on the flattened design. Absent entry = unknown =
    # today's conservative depth-1 answer.
    boundary_sync_depth: dict[str, int] = field(default_factory=dict)
    # The capture clock of each boundary virtual sink, and, for a sink
    # whose proven chain ends on an output port of the block, the parent
    # bit that output drives (rtl-buddy-cdc#405). With them a chain that
    # runs across the boundary — parent stages into the block, or the
    # block's stages on into the parent — is measured whole, as the flat
    # walk measures it (:func:`_effective_sync_chain_depth`).
    boundary_sink_clocks: dict[str, str | None] = field(default_factory=dict)
    boundary_chain_exits: dict[str, Bit] = field(default_factory=dict)
    # The proven chain behind each sink, stage by stage with its clock
    # edge (instance-qualified names), for CDC-016 (rtl-buddy-cdc#405).
    boundary_chain_stages: dict[str, tuple[tuple[str, int], ...]] = field(
        default_factory=dict
    )
    # Comb cells between a sink's pin and the first stage behind it, and
    # the stage a comb cell after a depth-1 first stage feeds (CDC-014's
    # shape), instance-qualified (rtl-buddy-cdc#405).
    boundary_sink_comb_hops: dict[str, int] = field(default_factory=dict)
    boundary_inter_stage: dict[str, str] = field(default_factory=dict)
    # Per abstracted block input pin (``"<instance>.<port>"``), the flops
    # inside whose reset it drives: ``(pin label, instance-qualified flop,
    # clock, reset-synchroniser stage)`` (rtl-buddy-cdc#405). RDC-001 /
    # RDC-003 / CDC-015 read them as the flat run reads those flops.
    boundary_reset_pins: dict[str, tuple[ResetPinFact, ...]] = field(
        default_factory=dict
    )
    # Per abstracted block input pin (``"<instance>.<port>"``), what the
    # body does with it besides a flop capture (rtl-buddy-cdc#408): the
    # clock muxes / gates it controls (CDC-010), the latches it feeds
    # (CDC-017), whether its captures are gated (CDC-004 / CDC-012).
    boundary_pin_facts: dict[str, PinFacts] = field(default_factory=dict)
    # Each parent bit an abstracted block's output drives, as the source
    # the parent's backward walks stop at (rtl-buddy-cdc#405).
    boundary_sources: dict[Bit, BoundarySource] = field(default_factory=dict)
    # Input-port groups that RECONVERGE inside an abstracted block (#261),
    # keyed by instance name. Each member is a set of the block's input port
    # names whose captured values recombine internally. CDC-005 re-raises at
    # the boundary when two crossings from the SAME source flop enter two
    # ports of one recorded group — the reconvergence the star-collapse
    # severs and #259 had to decline over.
    boundary_reconvergence: dict[str, frozenset[frozenset[str]]] = field(
        default_factory=dict
    )
    # Clock-trace hop budget this context was built with (``--clock-trace-depth``).
    # Rules that need to re-walk the clock network themselves — CDC-023's
    # combine report — must use the SAME budget as ``domains`` above, or the
    # two views of the clock network could disagree at a non-default depth.
    max_depth: int = 16
    # Lazily-filled memo of top-level output cones and launch domains,
    # shared by CDC-024 and CDC-025 so each output's cone is walked once
    # per run however many output rules consult it (#329). Keyed by
    # ``id(clock_spec)``; see :func:`_output_launch_index`. Empty until an
    # output rule runs, so a design no output rule cares about pays nothing.
    output_launch_memo: dict[int, _OutputLaunchIndex] = field(
        default_factory=dict, compare=False, repr=False
    )
    # Lazily-filled memo of ``ClockSpec.port_typing(module)`` per spec
    # (rtl-buddy-cdc#394), for the rules that ask a port bit's clock once
    # per cell; see :func:`_port_typing`.
    port_typing_memo: dict[int, PortTyping] = field(
        default_factory=dict, compare=False, repr=False
    )

    # --- views built on first use (issue #324) -----------------------------
    #
    # The RDC rules each used to rebuild the reset-side views from
    # ``module``: one run called ``assign_reset_domains`` 11x and
    # ``find_reset_synchronizers`` 5x; CDC-008 and CDC-010 each walked the
    # clock network. They are ``cached_property`` rather than fields so
    # contexts that never reach those rules (the domain map's, a standalone
    # CDC rule's, the compositional pass's) don't pay for them, and so they
    # stay out of ``==`` / ``repr``. Each is a pure function of the fields
    # above, built at most once per context. Callers must treat the results
    # as read-only: every rule sees the same objects.

    @cached_property
    def reset_bit_drivers(self) -> dict[Bit, tuple[str, str]]:
        """``bit_drivers`` in :mod:`rtl_buddy_cdc.reset_domain`'s
        ``(cell, output-port)`` shape. Both maps scan the same cells and
        pins in the same order with last-writer-wins, so dropping the
        index gives exactly ``reset_domain._bit_drivers(module)``."""
        return {b: (cell, port) for b, (cell, port, _) in self.bit_drivers.items()}

    @cached_property
    def reset_domains(self) -> dict[str, ResetDomain]:
        """Per-flop reset classification:
        :func:`~rtl_buddy_cdc.reset_domain.assign_reset_domains`."""
        from rtl_buddy_cdc.reset_domain import assign_reset_domains

        return assign_reset_domains(
            self.module,
            flops=self.flops,
            drivers=self.reset_bit_drivers,
            lane_drivers=self.bit_drivers,
            reader_counts=self.reader_counts,
        )

    @cached_property
    def reset_synchronizers(self) -> frozenset[str]:
        """Recognised reset-synchroniser members (structural chains plus
        the user's ``reset_sync`` marks): the ``recognised_syncs`` set
        RDC-002 / -004 / -005 / -006 / -008 skip."""
        from rtl_buddy_cdc.reset_domain import find_reset_synchronizers

        return frozenset(
            find_reset_synchronizers(
                self.module,
                self.domains,
                extra_synchronizers=self.reset_sync_flop_names,
                reset_domains=self.reset_domains,
                flops=self.flops,
                bit_drivers=self.reset_bit_drivers,
            )
        )

    @cached_property
    def reset_sync_chains(self) -> tuple[ResetSyncChain, ...]:
        """Structurally recognised reset-synchroniser chains (RDC-007):
        :func:`~rtl_buddy_cdc.reset_domain.iter_reset_sync_chains`."""
        from rtl_buddy_cdc.reset_domain import iter_reset_sync_chains

        return tuple(
            iter_reset_sync_chains(
                self.module,
                self.domains,
                reset_domains=self.reset_domains,
                flops=self.flops,
                bit_drivers=self.reset_bit_drivers,
            )
        )

    @cached_property
    def boundary_source_by_label(self) -> dict[str, BoundarySource]:
        """:attr:`boundary_sources` keyed by ``"<instance>.<port>"``."""
        return {src.label: src for src in self.boundary_sources.values()}

    @cached_property
    def boundary_sink_by_bit(self) -> dict[Bit, str]:
        """The single parent bit feeding each boundary sink with a proven
        depth, mapped to the sink's name (``"<instance>.<port>"``)."""
        out: dict[Bit, str] = {}
        for sink in self.boundary_sync_depth:
            inst, _, port = sink.rpartition(".")
            cell = self.module.cells.get(inst)
            bits = cell.connections.get(port, ()) if cell is not None else ()
            if len(bits) == 1 and isinstance(bits[0], int):
                out[bits[0]] = sink
        return out

    @cached_property
    def clock_network_events(
        self,
    ) -> tuple[list[ClockCombine], dict[str, frozenset[Bit]]]:
        """:func:`~rtl_buddy_cdc.domain.clock_network_events` for this
        context's spec and hop budget, with the abstracted instances'
        clock pins as sinks: CDC-023 reads the combines, CDC-010 the
        controls; one walk serves both."""
        if self.clock_spec is None:
            return [], {}
        return clock_network_events(
            self.module,
            max_depth=self.max_depth,
            extra_sinks=self.boundary_clock_sinks,
            **self.clock_spec.clock_root_inputs(),
        )

    @cached_property
    def clock_network_cells(self) -> frozenset[str]:
        """:func:`_clock_network_cells` for this module. CDC-008 and
        CDC-010 both consult it; built once."""
        return frozenset(
            _clock_network_cells(
                self.module,
                self.bit_drivers,
                flops=self.flops,
                extra_clock_bits=self.boundary_clock_sinks.values(),
            )
        )


def _build_context(
    module: Module,
    clock_spec: ClockSpec | None,
    *,
    reset_hints: ResetHints | None = None,
    boundary_modules: frozenset[str] = frozenset(),
    blackbox_modules: frozenset[str] = frozenset(),
    boundary_clock_pins: dict[str, frozenset[str]] | None = None,
    boundary_sync_depth: dict[str, int] | None = None,
    boundary_reconvergence: dict[str, frozenset[frozenset[str]]] | None = None,
    boundary_user_syncs: frozenset[str] = frozenset(),
    boundary_sink_clocks: dict[str, str | None] | None = None,
    boundary_chain_exits: dict[str, Bit] | None = None,
    boundary_chain_stages: dict[str, tuple[tuple[str, int], ...]] | None = None,
    boundary_sources: dict[Bit, BoundarySource] | None = None,
    boundary_sink_comb_hops: dict[str, int] | None = None,
    boundary_inter_stage: dict[str, str] | None = None,
    boundary_reset_pins: dict[str, tuple[ResetPinFact, ...]] | None = None,
    boundary_pin_facts: dict[str, PinFacts] | None = None,
    max_depth: int = 16,
) -> _RuleContext:
    """Compute the per-``run_all`` cached views in one pass.

    Pure function of ``(module, clock_spec)``; safe to call multiple
    times but pointless — the whole point is amortising the work
    across rules.

    ``max_depth`` is the clock-trace hop budget forwarded to
    :func:`~rtl_buddy_cdc.domain.assign_domains` (default 16, surfaced
    as ``--clock-trace-depth``). It must match the budget the crossing
    walk uses so ``ctx.domains`` — the rule-context per-flop domain
    view, consulted by CDC-010 and the domain-map path — agrees with
    the crossings list at any depth. See issue #263.

    The other clock inputs come from ``clock_spec`` itself
    (``clock_spec.clock_root_inputs()``): generated-clock pins, the
    canonical-name normaliser, the declared-clock leg choice and the
    case constants — the bundle the CLI hands ``find_crossings``. A
    context built with fewer of them than the crossing walk disagrees
    with the crossings about a flop's domain: a synchroniser clocked by
    a pin-declared generated clock read as depth 1, and so did every
    synchroniser on a clock whose ``-name`` differs from its port
    (rtl-buddy-cdc#358). Callers that build crossings without an SDC
    bundle (unit tests) pass the same spec's bundle to ``find_crossings``.

    ``clock_spec``'s ``set_*_delay`` pattern targets are resolved against
    ``module`` first, in place and once per spec and netlist
    (:func:`rtl_buddy_cdc.sdc_objects.resolve_port_delays`), so a rule
    reading ``clock_spec.port_clock`` sees the ports a bus glob types on
    the API path as it does on the CLI path (rtl-buddy-cdc#386).
    """
    if clock_spec is not None:
        # Imported here: ``sdc_objects`` imports this module.
        from rtl_buddy_cdc.sdc_objects import resolve_port_delays

        clock_spec.partial_warnings.extend(resolve_port_delays(module, clock_spec))
    flops = tuple(find_flops(module))
    flops_by_d = _index_flops_by_d(flops)
    bit_drivers = _bit_drivers(module)
    abstracted = boundary_modules | blackbox_modules
    if abstracted:
        # An abstracted block's output pin is not a cell output the walks
        # know: one literally named ``Q`` or ``Y`` would read as a flop's
        # ``Q`` or a gate's ``Y`` and a backward walk would stop at a
        # nameless "register", or walk on through every input of the block,
        # clock pins included (rtl-buddy-cdc#408). Left undriven, the bit
        # is where the walks stop and look up the pin's
        # ``boundary_sources`` entry, as for any other pin name.
        bit_drivers = {
            b: drv
            for b, drv in bit_drivers.items()
            if module.cells[drv[0]].type not in abstracted
        }
    # One trace per flop gives both views: the raw root (CDC-021 needs
    # the port name of an undeclared clock) and, through the same
    # ``clock_for_port`` the crossing walk applies, the domain.
    normalise: Callable[[str], str | None] | None = None
    if clock_spec is not None:
        clock_inputs = clock_spec.clock_root_inputs()
        root_of = clock_root_resolver(module, max_depth=max_depth, **clock_inputs)
        normalise = clock_inputs["clock_for_port"]
    else:
        root_of = clock_root_resolver(module, max_depth=max_depth)
    clock_roots: dict[str, str | None] = {}
    domains: dict[str, str | None] = {}
    for f in flops:
        root = root_of(f.clk)
        clock_roots[f.cell.name] = root
        if root is not None and normalise is not None:
            root = normalise(root) or root
        domains[f.cell.name] = root
    # An abstracted instance's clock pins root by the same walk
    # (rtl-buddy-cdc#402).
    clock_sinks = boundary_clock_sinks(module, boundary_clock_pins or {})
    clock_sink_roots = {name: root_of(bit) for name, bit in clock_sinks.items()}

    # Forward index: same shape as ``bit_drivers`` but for *inputs*.
    # CLK is excluded (clock pins are walked separately by the clock-
    # network tracer); other pin names — D, A, B, S, SEL, EN, ARST, … —
    # all count as data consumers. Output pins are excluded by the same
    # test ``_bit_reader_count`` uses, so a blackbox's ``dout`` is not
    # listed as a consumer of the net it drives. Module output ports are
    # readers too but are not *cell* sites, so they are counted in
    # ``reader_counts`` and not listed here.
    consumers_builder: dict[Bit, list[tuple[str, str, int]]] = {}
    for cell in module.cells.values():
        for port_name, bits in cell.connections.items():
            if port_name == "CLK" or cell.is_output_pin(port_name):
                continue
            for idx, b in enumerate(bits):
                if isinstance(b, int):
                    consumers_builder.setdefault(b, []).append(
                        (cell.name, port_name, idx)
                    )
    bit_consumers: dict[Bit, tuple[tuple[str, str, int], ...]] = {
        bit: tuple(entries) for bit, entries in consumers_builder.items()
    }

    reader_counts = _bit_reader_count(module)

    d_bit_to_single_bit_flop: dict[Bit, Flop] = {}
    for f in flops:
        if len(f.d) == 1 and isinstance(f.d[0], int):
            d_bit_to_single_bit_flop[f.d[0]] = f
    srst_mux_data_bit_to_single_bit_flop = _srst_mux_data_bit_to_single_bit_flop(
        module, d_bit_to_single_bit_flop, bit_drivers, reader_counts
    )

    return _RuleContext(
        module=module,
        clock_spec=clock_spec,
        flops=flops,
        flops_by_d=flops_by_d,
        domains=domains,
        clock_roots=clock_roots,
        bit_drivers=bit_drivers,
        bit_consumers=bit_consumers,
        reader_counts=reader_counts,
        user_syncs=frozenset(user_sync_flop_names(module)) | boundary_user_syncs,
        user_grays=frozenset(user_gray_flop_names(module)),
        user_statics=frozenset(user_static_flop_names(module)),
        user_handshakes=frozenset(user_handshake_flop_names(module)),
        user_glitchless_mux_bits=frozenset(user_glitchless_clock_mux_bits(module)),
        d_bit_to_single_bit_flop=d_bit_to_single_bit_flop,
        srst_mux_data_bit_to_single_bit_flop=srst_mux_data_bit_to_single_bit_flop,
        reset_sync_flop_names=frozenset(
            user_reset_sync_flop_names(module, hints=reset_hints)
        ),
        reset_polarity_overrides=user_reset_polarity_overrides(
            module, hints=reset_hints
        ),
        boundary_modules=boundary_modules,
        blackbox_modules=blackbox_modules,
        boundary_clock_pins=boundary_clock_pins or {},
        boundary_clock_sinks=clock_sinks,
        boundary_clock_roots=clock_sink_roots,
        boundary_sync_depth=boundary_sync_depth or {},
        boundary_sink_clocks=boundary_sink_clocks or {},
        boundary_chain_exits=boundary_chain_exits or {},
        boundary_chain_stages=boundary_chain_stages or {},
        boundary_sources=boundary_sources or {},
        boundary_sink_comb_hops=boundary_sink_comb_hops or {},
        boundary_inter_stage=boundary_inter_stage or {},
        boundary_reset_pins=boundary_reset_pins or {},
        boundary_pin_facts=boundary_pin_facts or {},
        boundary_reconvergence=boundary_reconvergence or {},
        max_depth=max_depth,
    )


# --- helpers ----------------------------------------------------------------


# SV attributes that mark a flop as a user-vetted synchronizer first
# stage. Attach to the wire/reg declaration the flop drives, e.g.::
#
#     (* cdc_sync *) logic dst_q;
#
# Yosys preserves the attribute on the *netname* (not the cell), so
# we map back from a tagged netname's bits to the flop whose Q
# produces them. Multiple aliases are accepted so projects using
# other common synthesis-attribute tags don't have to rename.
USER_SYNC_ATTRS: frozenset[str] = frozenset({"cdc_sync", "synchronizer", "async_reg"})


def user_sync_flop_names(module: Module) -> set[str]:
    """Return cell names of flops whose Q is named via a wire annotated
    with one of the :data:`USER_SYNC_ATTRS`. These are treated by
    CDC-001 / CDC-002 / CDC-003 / CDC-006 as "trust-me, this is a
    correctly-engineered synchronizer" — the structural rule passes
    skip them.

    Attribute names are matched **case-insensitively** (#275). The
    ``async_reg`` alias exists to honour the Xilinx synthesis attribute,
    but Xilinx (and the XPM CDC macro sources) spell it
    ``(* ASYNC_REG = "TRUE" *)`` and Yosys preserves the attribute name
    verbatim — so a case-sensitive match never fired on the very idiom
    the alias was added for."""
    sync_bits: set[Bit] = set()
    for nn in module.netnames.values():
        if USER_SYNC_ATTRS & {a.lower() for a in nn.attributes}:
            for b in nn.bits:
                if isinstance(b, int):
                    sync_bits.add(b)
    if not sync_bits:
        return set()
    out: set[str] = set()
    for f in find_flops(module):
        if any(isinstance(b, int) and b in sync_bits for b in f.q):
            out.add(f.cell.name)
    return out


# Companion to USER_SYNC_ATTRS: an explicit gray-coded promise. Attach
# to the source-side bus wire (the gray counter's output) to suppress
# CDC-004 false positives when the structural detector can't see the
# multi-bit sync chain (e.g. across a module boundary that hasn't been
# flattened, or when the chain is implemented in a non-canonical way).
USER_GRAY_ATTRS: frozenset[str] = frozenset({"cdc_gray", "gray_code"})


# Reset-side counterpart of USER_SYNC_ATTRS — mark a flop as a
# user-vetted reset-synchroniser stage. Consumed by
# :func:`rtl_buddy_cdc.reset_domain.find_reset_synchronizers` as an
# alternate match path so RDC-002 / RDC-004 / RDC-005 skip the marked
# flops without needing to match the constant-fed-D structural shape.
# Useful for sync chains whose head's D is fed by an upstream signal
# (rather than a literal constant) — the structural recogniser is
# deliberately conservative and would otherwise miss them.
USER_RESET_SYNC_ATTRS: frozenset[str] = frozenset({"reset_sync", "reset_synchronizer"})


def user_reset_sync_flop_names(
    module: Module, *, hints: ResetHints | None = None
) -> set[str]:
    """Cell names of flops whose Q is named via a wire annotated with
    ``(* reset_sync *)`` (or :data:`USER_RESET_SYNC_ATTRS` aliases),
    optionally unioned with synchroniser entries from a YAML hints
    file (issue #129). Treated by the RDC rule pack as a vetted
    reset-synchroniser stage regardless of the flop's structural
    shape.

    SV attribute and hints set-union with no precedence question:
    both sides mark the same kind of fact (this cell is a sync
    stage). Disagreement isn't possible — neither side has a "not
    a sync stage" assertion."""
    sync_bits: set[Bit] = set()
    for nn in module.netnames.values():
        if USER_RESET_SYNC_ATTRS & set(nn.attributes):
            for b in nn.bits:
                if isinstance(b, int):
                    sync_bits.add(b)
    out: set[str] = set()
    if sync_bits:
        for f in find_flops(module):
            if any(isinstance(b, int) and b in sync_bits for b in f.q):
                out.add(f.cell.name)
    if hints is not None:
        out |= hints.synchronizer_cell_names(module)
    return out


def user_gray_flop_names(module: Module) -> set[str]:
    """Cell names of source flops whose Q is named via a wire annotated
    with ``(* cdc_gray *)``. CDC-004 treats those bus crossings as safe
    by fiat (the user is asserting only one bit changes per cycle)."""
    gray_bits: set[Bit] = set()
    for nn in module.netnames.values():
        if USER_GRAY_ATTRS & set(nn.attributes):
            for b in nn.bits:
                if isinstance(b, int):
                    gray_bits.add(b)
    if not gray_bits:
        return set()
    out: set[str] = set()
    for f in find_flops(module):
        if any(isinstance(b, int) and b in gray_bits for b in f.q):
            out.add(f.cell.name)
    return out


# Quasi-static signals: configuration / mode bits programmed once at
# boot and held constant during the operating window. Structurally
# they're cross-domain crossings without a synchroniser, but the
# metastability failure mode the CDC rules target (transitioning
# value sampled mid-flight) cannot occur — the value is not
# transitioning. Attach to the source-side flop's wire/reg
# declaration::
#
#     (* cdc_static *) logic [7:0] cfg_mode_q;
#
# Suppresses CDC-001 / CDC-002 / CDC-003 / CDC-004 on crossings that
# *originate* at the tagged flop. Same Yosys attribute-on-netname
# placement convention as ``cdc_sync`` / ``cdc_gray``. CDC-005
# (reconvergence) deliberately stays live — reconvergent fanout of a
# static signal merged with a non-static signal is still a coherent
# hazard worth surfacing.
USER_STATIC_ATTRS: frozenset[str] = frozenset({"cdc_static", "quasi_static"})


def user_static_flop_names(module: Module) -> set[str]:
    """Cell names of source flops whose Q is named via a wire annotated
    with ``(* cdc_static *)`` (or :data:`USER_STATIC_ATTRS` aliases).
    CDC-001 / CDC-002 / CDC-003 / CDC-004 skip crossings whose source
    flop is in this set — the user is asserting the value is
    runtime-constant during operation, so cross-domain sampling is
    coherent by construction."""
    static_bits: set[Bit] = set()
    for nn in module.netnames.values():
        if USER_STATIC_ATTRS & set(nn.attributes):
            for b in nn.bits:
                if isinstance(b, int):
                    static_bits.add(b)
    if not static_bits:
        return set()
    out: set[str] = set()
    for f in find_flops(module):
        if any(isinstance(b, int) and b in static_bits for b in f.q):
            out.add(f.cell.name)
    return out


# Four-phase req/ack handshake primitive (issue #247). Attach to the
# registers that *participate* in a sanctioned vector-CDC handshake (the
# canonical `ip_cdc_handshake` shape): the source-side req toggle, the
# held payload register, and the destination-side capture register::
#
#     (* cdc_handshake *) logic              src_req;     // toggle
#     (* cdc_handshake *) logic [WIDTH-1:0]  src_payload; // held stable
#     (* cdc_handshake *) logic [WIDTH-1:0]  dst_data;    // single capture
#
# The protocol makes the otherwise-flagged paths safe by construction:
#   - the payload is latched and held stable for the whole req→ack→done
#     window, so the sliced-bus reconvergence CDC-020 targets cannot
#     misresolve (no bit is mid-flight when the destination samples);
#   - the source is backpressured (``src_ready = (src_req == ack_in_src)``)
#     and cannot launch a new transfer until the destination acks, so the
#     fast→slow toggle event-loss CDC-013 targets cannot drop an event;
#   - the payload is stable under ``dst_valid``, so a *single* destination
#     register is the intended capture (not a missing CDC-001 second
#     stage), and feeding that capture through decode comb is ordinary
#     datapath, not a gate wedged between sync stages (CDC-014).
#
# Suppresses CDC-001 / CDC-013 / CDC-014 / CDC-020 on the crossing keyed
# at the tagged flop. Same attribute-on-netname placement convention as
# ``cdc_sync`` / ``cdc_gray`` / ``cdc_static``. This is the opt-in escape
# hatch from issue #247 — mark the blessed primitive once and every
# instance is recognised, retiring the per-instance waivers.
USER_HANDSHAKE_ATTRS: frozenset[str] = frozenset({"cdc_handshake", "req_ack_handshake"})


def user_handshake_flop_names(module: Module) -> set[str]:
    """Cell names of flops whose Q is named via a wire annotated with
    ``(* cdc_handshake *)`` (or :data:`USER_HANDSHAKE_ATTRS` aliases).
    CDC-001 / CDC-013 / CDC-014 / CDC-020 skip the crossing keyed at a
    flop in this set — the user is asserting the flop participates in a
    sanctioned four-phase req/ack handshake whose protocol makes the
    structural pattern safe (see :data:`USER_HANDSHAKE_ATTRS`)."""
    handshake_bits: set[Bit] = set()
    for nn in module.netnames.values():
        if USER_HANDSHAKE_ATTRS & set(nn.attributes):
            for b in nn.bits:
                if isinstance(b, int):
                    handshake_bits.add(b)
    if not handshake_bits:
        return set()
    out: set[str] = set()
    for f in find_flops(module):
        if any(isinstance(b, int) and b in handshake_bits for b in f.q):
            out.add(f.cell.name)
    return out


# Glitchless clock-mux promise (issue #208 / G-9). Attach to the
# *select* wire of a hand-built glitchless 2-input clock mux (the
# textbook cross-coupled-latch shape: two ``$dlatch``es per leg
# gated by the inverted clocks, ANDed with their respective clocks,
# ORed for the output). The cross-coupled latching makes an
# asynchronous select safe — synchronising the select onto one of
# the gated clocks would actually break the glitchless property,
# so CDC-010's standard fix advice does not apply.
#
# Suppression is by *net* (not by source flop): the attribute is on
# the select wire itself; CDC-010 skips when any control-pin bit it
# walks belongs to a tagged netname.
USER_GLITCHLESS_CLOCK_MUX_ATTRS: frozenset[str] = frozenset(
    {"glitchless_clock_mux", "glitchless_mux", "glitchfree_clock_mux"}
)


def user_glitchless_clock_mux_bits(module: Module) -> set[Bit]:
    """Return the set of net bits annotated with
    :data:`USER_GLITCHLESS_CLOCK_MUX_ATTRS`.

    CDC-010 consults this set when walking each clock-network cell's
    control pin: if any control bit is a member, the rule treats the
    cell as a user-vetted glitchless mux and stays silent on that
    pin. The attribute is the user's explicit "I built a glitchless
    mux around this select, trust me" promise, parallel to
    ``(* cdc_sync *)`` for synchronisers and ``(* cdc_gray *)`` for
    gray-coded buses.
    """
    out: set[Bit] = set()
    for nn in module.netnames.values():
        if USER_GLITCHLESS_CLOCK_MUX_ATTRS & set(nn.attributes):
            for b in nn.bits:
                if isinstance(b, int):
                    out.add(b)
    return out


# DFT / scan-mode declaration (issue #44). Attach to the top-level
# *input port* that carries the test-mode / scan-enable signal::
#
#     (* scan_en *) input logic scan_en,
#
# The classic shape it names is the DFT clock mux — ``$mux(S=scan_en,
# A=func_clk, B=scan_clk)`` — wedged in front of a flop's ``CLK`` so
# the scan chain can shift on a dedicated tester clock. Structurally
# that mux mixes two asynchronous clocks into one net, so the
# crossings behind it read as ordinary CDC failures even though the
# two modes are mutually exclusive in time and the scan path is never
# exercised in functional operation.
#
# Recognition only in this phase: nothing consults the helper yet, so
# no fixture's findings move. Issue #45 wires it into the rule pack
# behind an opt-in ``--ignore-scan-mode`` flag — deliberately opt-in,
# because a DFT structure that is genuinely live in mission mode is a
# real hazard and silently dropping it would be unsound.
#
# Attribute names are matched **case-insensitively**, following
# :func:`user_sync_flop_names` (#275): DFT signal names arrive from
# vendor / insertion-tool flows in every case convention
# (``SCAN_EN``, ``ScanEn``, ``test_mode``), and a case-sensitive match
# would silently miss the majority of them.
SCAN_MODE_ATTRS: frozenset[str] = frozenset(
    {"scan_en", "scan_mode", "test_mode", "dft_scan_en"}
)


def scan_mode_port_names(module: Module) -> set[str]:
    """Return the names of top-level **input ports** whose netname
    carries one of the :data:`SCAN_MODE_ATTRS`.

    Same attribute-on-netname mechanics as the ``user_*`` helpers
    above — Yosys preserves a declaration attribute on the netname,
    not on the cell — with the ``user_reset_polarity_overrides``
    restriction to *ports*: a scan-enable is by definition an external
    test-mode pin, and an internal net carrying the attribute conveys
    nothing the rule pack can act on, so it is ignored rather than
    guessed at.

    Attribute **values** are not consulted; presence is the whole
    signal (``(* scan_en *)`` and ``(* scan_en = "1" *)`` are the
    same declaration).
    """
    port_names = {p.name for p in module.ports.values() if p.direction == "input"}
    out: set[str] = set()
    for nn_name, nn in module.netnames.items():
        if nn_name not in port_names:
            continue
        if SCAN_MODE_ATTRS & {a.lower() for a in nn.attributes}:
            out.add(nn_name)
    return out


def scan_mode_clock_select_flops(
    module: Module,
    *,
    pin_clocks: dict[str, str] | None = None,
    clock_for_port: Callable[[str], str | None] | None = None,
    declared_clock_for_port: Callable[[str], str | None] | None = None,
    max_depth: int = 16,
    case_analysis: Mapping[str, str] | None = None,
    extra_sinks: Mapping[str, Bit] | None = None,
) -> set[str]:
    """Cell names of flops whose ``CLK`` network is steered by a
    scan-mode port (issue #45).

    The DFT shape this names is the scan clock mux —
    ``$mux(S=scan_en, A=func_clk, B=scan_clk)`` in front of a flop's
    ``CLK`` — plus its clock-gate variant, where a ``test_mode`` pin
    forces an ICG's enable. Both are found by
    :func:`~rtl_buddy_cdc.domain.find_scan_mode_flops`, which attaches a
    recorder to the *same* clock-root walk that assigns the flop's
    domain, rather than re-deriving the clock network here.

    This function supplies that walk's ``is_scan_control`` predicate:
    backward-walk a cell's control bits through combinational logic to
    the top-level input ports they come from, and answer yes when any
    of them is tagged with a :data:`SCAN_MODE_ATTRS` attribute. Going
    through :func:`_backward_fanin` rather than testing the control bit
    directly is what lets ``!scan_en`` or ``scan_en | test_mode`` count
    — a scan-enable rarely reaches the mux unmodified.

    Returns an empty set immediately when the design declares no
    scan-mode port at all, which is the overwhelmingly common case and
    skips the walk entirely.

    ``extra_sinks`` (an abstracted instance's clock pins, rtl-buddy-cdc#402)
    are walked too and named in the result when steered.
    """
    ports = scan_mode_port_names(module)
    if not ports:
        return set()
    drivers: dict[Bit, tuple[str, str, int]] = {}
    for cell in module.cells.values():
        for out_port in _OUTPUT_PINS:
            for idx, b in enumerate(cell.connections.get(out_port, ())):
                if isinstance(b, int):
                    drivers[b] = (cell.name, out_port, idx)

    def is_scan_control(control_bits: tuple[Bit, ...]) -> bool:
        _flops, reached_ports = _backward_fanin(module, control_bits, drivers)
        return bool(ports & reached_ports)

    return find_scan_mode_flops(
        module,
        is_scan_control=is_scan_control,
        pin_clocks=pin_clocks,
        clock_for_port=clock_for_port,
        declared_clock_for_port=declared_clock_for_port,
        max_depth=max_depth,
        case_analysis=case_analysis,
        extra_sinks=extra_sinks,
    )


# Reset-port polarity declaration (issue #107). Attach to a top-level
# reset port to assert "this signal is active-<low|high>" regardless of
# what Yosys infers from a downstream flop's edge sensitivity. Consumed
# by RDC-002, which fires when a flop's inferred reset-pin polarity
# disagrees with the user's port-level declaration — the classic
# "designer added a posedge flop on a port the rest of the design
# treats as active-low" wiring bug.
#
# Value syntax: ``(* reset_polarity = "low" *)`` or ``"high"``. Anything
# else is ignored (warned-quietly). The bare form
# ``(* reset_polarity *)`` (no value) is also ignored — without a
# polarity string the attribute conveys nothing useful.
USER_RESET_POLARITY_ATTRS: frozenset[str] = frozenset({"reset_polarity"})


def user_reset_polarity_overrides(
    module: Module, *, hints: ResetHints | None = None
) -> dict[str, Literal["high", "low"]]:
    """Map top-level reset *port* name → user-declared polarity.

    Walks ``module.netnames`` looking for the
    :data:`USER_RESET_POLARITY_ATTRS` attribute. When the netname
    coincides with a top-level input port and the attribute value is
    one of ``"high"`` / ``"low"`` (case-insensitive), the port is
    recorded in the returned map.

    The attribute is interpreted as a *port-level* declaration only;
    internal nets with the attribute are silently ignored. Rationale:
    the consumer rule (RDC-002 port-override variant) reconciles flop
    polarity against an external source-of-truth, which only the
    top-level port boundary represents.

    Values that don't decode (numeric strings, typos like ``"lo"``)
    are skipped rather than raised — the analyzer's tolerance for
    malformed-but-non-fatal user input matches the rest of the SV
    attribute handling.

    When ``hints`` is supplied, port hints from the YAML file (#129)
    overlay the SV-attribute map: hints win on disagreement (the
    file is the explicit override; the attribute is the in-RTL
    default). Hints are *only* applied to ports that actually exist
    on the module — a hint for an unknown port name is silently
    ignored here, but the loader's strict validation catches
    anything earlier in the pipeline that's obviously wrong.
    """
    out: dict[str, Literal["high", "low"]] = {}
    port_names = {p.name for p in module.ports.values() if p.direction == "input"}
    for nn_name, nn in module.netnames.items():
        if nn_name not in port_names:
            continue
        for attr in USER_RESET_POLARITY_ATTRS:
            raw = nn.attributes.get(attr)
            if raw is None:
                continue
            value = raw.strip().lower()
            if value == "high":
                out[nn_name] = "high"
                break
            if value == "low":
                out[nn_name] = "low"
                break
    if hints is not None:
        for name, pol in hints.port_polarity_overrides().items():
            if name in port_names:
                out[name] = pol
    return out


# Pin names whose connections are *outputs* of a cell (so we never walk
# backward through them). All other pins are treated as inputs for the
# purpose of fanin walks.
_OUTPUT_PINS: frozenset[str] = frozenset({"Y", "Q"})


def _backward_fanin(
    module: Module,
    start_bits: tuple[Bit, ...],
    drivers: dict[Bit, tuple[str, str, int]],
    max_depth: int = 12,
    *,
    port_bits: set[Bit] | None = None,
) -> tuple[set[str], set[str]]:
    """Reverse-BFS through combinational cells.

    Returns ``(flop_cell_names, input_port_names)`` — every flop ``Q``
    and every top-level *input* port reached. Useful when a rule needs
    to distinguish "the upstream is a registered flop" from "the
    upstream is an external pin". ``port_bits``, when given, collects the
    input-port bits reached — what a port typed bit by bit needs
    (rtl-buddy-cdc#394).
    """
    flops: set[str] = set()
    ports: set[str] = set()
    seen: set[Bit] = set()
    frontier: list[tuple[Bit, int]] = [(b, 0) for b in start_bits if isinstance(b, int)]
    while frontier:
        nxt: list[tuple[Bit, int]] = []
        for bit, depth in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            drv = drivers.get(bit)
            if drv is None:
                port = module.port_of_bit(bit)
                if port is not None and port.direction == "input":
                    ports.add(port.name)
                    if port_bits is not None:
                        port_bits.add(bit)
                continue
            cell_name, port_name, _idx = drv
            cell = module.cells[cell_name]
            if port_name == "Q":
                flops.add(cell_name)
                continue
            if depth >= max_depth:
                continue
            for in_port, in_bits in cell.connections.items():
                if in_port in _OUTPUT_PINS:
                    continue
                for b in in_bits:
                    if isinstance(b, int):
                        nxt.append((b, depth + 1))
        frontier = nxt
    return flops, ports


def _port_typing(
    ctx: _RuleContext, module: Module, clock_spec: ClockSpec
) -> PortTyping:
    """``clock_spec.port_typing(module)``, built once per rule context."""
    typing = ctx.port_typing_memo.get(id(clock_spec))
    if typing is None or typing.spec is not clock_spec or typing.module is not module:
        typing = clock_spec.port_typing(module)
        ctx.port_typing_memo[id(clock_spec)] = typing
    return typing


# The values a fix hint writes where an SDC command needs a number the
# analyzer cannot know: the external delay of a ``set_input_delay`` /
# ``set_output_delay`` and the period of a ``create_clock``. Every hint is
# a complete command this tool parses as written (rtl-buddy-cdc#402), so
# pasting it works; the message says the value is a placeholder to replace.
SDC_HINT_DELAY = "0.0"
SDC_HINT_PERIOD = "10.0"

# A Tcl word that needs no quoting: anything else is braced, so a name
# carrying ``[`` / ``$`` / whitespace is not substituted or split.
_TCL_BARE_WORD = re.compile(r"[A-Za-z0-9_.:/-]+")


def _tcl_word(name: str) -> str:
    """``name`` as one literal Tcl word."""
    return name if _TCL_BARE_WORD.fullmatch(name) else "{" + name + "}"


def _sdc_port_word(label: str) -> str:
    """The ``get_ports`` operand naming the bits a port label shows.

    ``d`` → ``d``; ``d[3]`` → ``{d[3]}``; ``d[7:4,2:0]`` →
    ``{d[7:4] d[2:0]}``. Braced, or Tcl would read an index as command
    substitution; one name per run of the selection, because the
    label's comma list (:func:`~rtl_buddy_cdc.netlist.format_bit_select`)
    is not SDC (rtl-buddy-cdc#398). A ``hi:lo`` run is a bus range, which
    :mod:`rtl_buddy_cdc.sdc_objects` reads on both SDC backends, so a fix
    hint fed back to this tool types exactly the bits it names.
    """
    if "[" not in label:
        return label
    base, _sep, sel = label.rpartition("[")
    runs = sel.rstrip("]").split(",")
    return "{" + " ".join(f"{base}[{run}]" for run in runs) + "}"


def _reached_port_groups(
    typing: PortTyping, port: Port, reached: set[Bit]
) -> list[tuple[str | None, tuple[int, ...] | None]]:
    """:meth:`PortTyping.groups` of ``port`` restricted to the bits in
    ``reached`` (rtl-buddy-cdc#394). A port typed whole is one group,
    positions ``None``, however many of its bits were reached."""
    if not typing.is_per_bit(port.name):
        return typing.groups(port.name)
    return typing.groups(
        port.name, [i for i, b in enumerate(port.bits) if b in reached]
    )


def _forward_reachable_flops(
    module: Module,
    start_bits: tuple[Bit, ...],
    consumers: dict[Bit, tuple[tuple[str, str, int], ...]],
    max_depth: int = 12,
) -> set[str]:
    """Forward-BFS through combinational cells, mirror of
    :func:`_backward_fanin`.

    Starts at ``start_bits`` (typically a flop's ``Q`` bits), walks
    each consumer cell forward through its output bits, and returns
    the set of flop cell names whose ``D`` pin was reached. Stops at
    every flop boundary — flops aren't crossed, they're the answer.
    Stops at ``max_depth`` hops to bound the walk on huge designs;
    the ``seen`` set keeps the walk linear regardless.

    See also :func:`_forward_reachable_cells` for a broader variant
    that also records comb-cell consumers on the path — used by
    CDC-005's reconvergence filter, which must catch unregistered
    recombination too (e.g. a top-level output port driven directly
    by a comb cell combining two synchronized values).
    """
    reached: set[str] = set()
    seen: set[Bit] = set()
    expanded: set[str] = set()
    frontier: list[tuple[Bit, int]] = [(b, 0) for b in start_bits if isinstance(b, int)]
    while frontier:
        nxt: list[tuple[Bit, int]] = []
        for bit, depth in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            for cell_name, port_name, _idx in consumers.get(bit, ()):
                cell = module.cells[cell_name]
                if is_ff_cell(cell.type):
                    # Reached a flop — recorded if it's the D input, but
                    # never crossed regardless of which pin we hit.
                    if port_name == "D":
                        reached.add(cell_name)
                    continue
                if depth >= max_depth or cell_name in expanded:
                    continue
                # BFS reaches this cell at its shallowest depth first.
                expanded.add(cell_name)
                for out_port in _OUTPUT_PINS:
                    for b in cell.connections.get(out_port, ()):
                        if isinstance(b, int):
                            nxt.append((b, depth + 1))
        frontier = nxt
    return reached


def _forward_reachable_cells(
    module: Module,
    start_bits: tuple[Bit, ...],
    consumers: dict[Bit, tuple[tuple[str, str, int], ...]],
    max_depth: int = 12,
) -> set[str]:
    """Like :func:`_forward_reachable_flops` but records EVERY cell
    whose input is touched on the way — flops (via their D pin) and
    intermediate combinational cells alike.

    Recommended over the flop-only variant when the reconvergence
    point isn't necessarily a flop: e.g. CDC-005 must fire on a
    fixture whose two synchronized values recombine into a
    combinational reduction driving an unregistered output port.
    Two chains "reconverge" the moment any cell observes both
    values — registered or not.

    Each combinational cell is expanded at most once. The walk goes
    level by level, so a cell's first expansion is at its shallowest
    depth and a later one would only re-push the same outputs deeper;
    skipping it keeps a W-bit cell at O(W) instead of O(W^2) work.
    """
    reached: set[str] = set()
    seen: set[Bit] = set()
    expanded: set[str] = set()
    frontier: list[tuple[Bit, int]] = [(b, 0) for b in start_bits if isinstance(b, int)]
    while frontier:
        nxt: list[tuple[Bit, int]] = []
        for bit, depth in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            for cell_name, _port_name, _idx in consumers.get(bit, ()):
                cell = module.cells[cell_name]
                reached.add(cell_name)
                if is_ff_cell(cell.type):
                    # Flop boundary — recorded above, but don't cross.
                    continue
                if depth >= max_depth or cell_name in expanded:
                    continue
                expanded.add(cell_name)
                for out_port in _OUTPUT_PINS:
                    for b in cell.connections.get(out_port, ()):
                        if isinstance(b, int):
                            nxt.append((b, depth + 1))
        frontier = nxt
    return reached


def _backward_flop_fanin(
    module: Module,
    start_bits: tuple[Bit, ...],
    drivers: dict[Bit, tuple[str, str, int]],
    max_depth: int = 12,
    *,
    undriven: set[Bit] | None = None,
) -> set[str]:
    """Backward BFS through combinational cells; return the set of flop
    cell names whose ``Q`` is reached.

    Traversal stops at flop ``Q`` outputs, top-level ports, or constants.
    The depth bound exists only to keep pathological fanins bounded; for
    well-structured CDC patterns the answer converges quickly.

    Each combinational cell is expanded at most once (see
    :func:`_forward_reachable_cells`): its first expansion is at its
    shallowest depth, so a later one cannot reach anything new.

    ``undriven``, when given, collects the bits the walk stopped at for
    want of a driver: ports, and abstracted blocks' output pins
    (:func:`_backward_sources`).
    """
    flops: set[str] = set()
    seen: set[Bit] = set()
    expanded: set[str] = set()
    frontier: list[tuple[Bit, int]] = [(b, 0) for b in start_bits if isinstance(b, int)]
    while frontier:
        nxt: list[tuple[Bit, int]] = []
        for bit, depth in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            drv = drivers.get(bit)
            if drv is None:
                # bit comes from a top-level port or is a constant; the
                # caller will treat it as "untracked source" and decide
                if undriven is not None:
                    undriven.add(bit)
                continue
            cell_name, port, _idx = drv
            cell = module.cells[cell_name]
            if port == "Q":
                flops.add(cell_name)
                continue
            # combinational cell — walk back through every input pin
            if depth >= max_depth or cell_name in expanded:
                continue
            expanded.add(cell_name)
            for in_port, in_bits in cell.connections.items():
                if in_port in _OUTPUT_PINS:
                    continue
                for b in in_bits:
                    if isinstance(b, int):
                        nxt.append((b, depth + 1))
        frontier = nxt
    return flops


def _backward_sources(
    module: Module, start_bits: tuple[Bit, ...], ctx: _RuleContext
) -> dict[str, tuple[str | None, bool]]:
    """The registers behind ``start_bits``, abstracted blocks included.

    :func:`_backward_flop_fanin` plus the output pins of abstracted
    blocks the walk stops at (rtl-buddy-cdc#405): name → ``(clock,
    is_boundary)``, a flop by its cell name and clock domain, a block pin
    by ``"<instance>.<port>"`` and the clock the block launches it in —
    what the flops behind the pin give a flat walk.
    """
    undriven: set[Bit] | None = set() if ctx.boundary_sources else None
    names = _backward_flop_fanin(module, start_bits, ctx.bit_drivers, undriven=undriven)
    out: dict[str, tuple[str | None, bool]] = {
        n: (ctx.domains.get(n), False) for n in names
    }
    for b in undriven or ():
        src = ctx.boundary_sources.get(b)
        if src is not None:
            out[src.label] = (src.clock, True)
    return out


def _boundary_source_of(c: Crossing, ctx: _RuleContext) -> BoundarySource | None:
    """The abstracted block output ``c`` is launched from, if any."""
    if c.src_boundary is None:
        return None
    return ctx.boundary_source_by_label.get(".".join(c.src_boundary))


# What :func:`_backward_sources` returns: name -> (clock, is_boundary).
_Sources = dict[str, tuple[str | None, bool]]


def _boundary_reset_arrivals(
    module: Module, ctx: _RuleContext, labels: frozenset[str]
) -> list[tuple[ResetPinFact, Bit, _Sources]]:
    """Resets arriving at flops inside abstracted blocks (rtl-buddy-cdc#405).

    One ``(fact, pin bit, sources)`` per entry of
    ``ctx.boundary_reset_pins`` whose pin label is in ``labels``, with
    ``sources`` what :func:`_backward_sources` finds behind the block's
    input pin in the parent — the walk a flat run takes from the flop's
    reset pin, joined at the boundary.
    """
    out: list[tuple[ResetPinFact, Bit, _Sources]] = []
    for pin_label_full, entries in sorted(ctx.boundary_reset_pins.items()):
        inst, _, port = pin_label_full.rpartition(".")
        cell = module.cells.get(inst)
        bits = cell.connections.get(port, ()) if cell is not None else ()
        if not bits:
            continue
        sources: _Sources | None = None
        for fact in entries:
            if fact.pin not in labels:
                continue
            if sources is None:
                sources = _backward_sources(module, tuple(bits), ctx)
            out.append((fact, bits[0], sources))
    return out


_ASYNC_LABELS: frozenset[str] = frozenset({"ARST", "CLR", "SET", "ALOAD"})


def _source_desc(name: str, is_boundary: bool) -> str:
    """``flop x`` or ``abstracted block output u.q`` for a message."""
    return f"abstracted block output {name}" if is_boundary else f"flop {name}"


def _bit_drivers(module: Module) -> dict[Bit, tuple[str, str, int]]:
    """Map every driven net bit to its ``(cell, output-port, index)``.

    :class:`_RuleContext` caches this per ``run_all``; the standalone
    helper exists so a rule helper called without a context (a unit
    test, or the lazy-build path) can still resolve drivers.
    """
    drivers: dict[Bit, tuple[str, str, int]] = {}
    for cell in module.cells.values():
        for port_name in ("Y", "Q"):
            for idx, b in enumerate(cell.connections.get(port_name, ())):
                if isinstance(b, int):
                    drivers[b] = (cell.name, port_name, idx)
    return drivers


# ``_bit_reader_count`` (the one definition of "who reads this bit") and
# ``_sync_reset_lanes`` (a register's sync reset read the way ``opt_dff``
# folds it) live in :mod:`rtl_buddy_cdc.reset_domain`, which classifies a
# flop's reset with them too (rtl-buddy-cdc#394); the names here are the
# rule pack's.
_bit_reader_count = bit_reader_count
_sync_reset_lanes = sync_reset_lanes
_MAX_RESET_MUXES = MAX_RESET_MUXES


def _constant_leg_reset_mux_data_bits(
    head: Flop,
    module: Module,
    bit_drivers: dict[Bit, tuple[str, str, int]],
    reader_counts: dict[Bit, int],
    *,
    whole: bool = False,
) -> tuple[Bit, ...] | None:
    """The *data* leg behind the synchronous-reset muxes on ``head``'s
    ``D``, lane for lane, or ``None`` when no lane of ``D`` has one
    (issue #301).

    ``always_ff @(posedge clk) if (rst) q <= '0; else q <= {q[0], d};``
    lowers, after ``proc``, to a ``$mux`` in front of the flop: the shift
    vector on one leg, the constant reset value on the other, the reset
    on ``S``. ``opt_dff`` (and the slang frontend, CHANGELOG #86) fold the
    same source into an ``$sdff`` whose ``D`` is already the shift vector.
    The reset only forces lanes to a constant; it carries no data between
    lanes, so what is behind it is still the whole story for synchroniser
    depth and for what the flop samples.

    A lane's data bit is where :func:`_sync_reset_lanes` stops: the reset
    is read exactly where ``opt_dff`` folds it, lane by lane and through
    every chained reset mux of the lane's reset value (rtl-buddy-cdc#390;
    it used to be one mux, whole vector, ``x`` legs allowed, which made the
    ``proc`` and ``opt_dff`` forms of a chained or one-lane reset
    disagree). A lane with no reset keeps its ``D`` bit. What ``opt_dff``
    leaves on ``D`` is not looked through: an enable mux (one leg the
    flop's own ``Q``), a data mux with no constant leg, an ``x`` leg, a
    ``$pmux``, a mux output with another reader — the extra reader would
    leak a pre-flop value out of a synchroniser.

    ``whole`` asks for the case where ``opt_dff`` keeps the register one
    cell: every lane reset, all by the same selects. Otherwise it slices
    the register, and a test of the whole register (the next stage of a
    multi-bit synchroniser, a gated capture) has no single flop to match
    in that form.
    """
    lanes = _sync_reset_lanes(head, module, bit_drivers, reader_counts)
    resets = {r for _, r in lanes}
    if not any(resets):
        return None
    if whole and (len(resets) != 1 or frozenset() in resets):
        return None
    return tuple(bit for bit, _ in lanes)


def _srst_mux_data_bit_to_single_bit_flop(
    module: Module,
    d_bit_to_single_bit_flop: dict[Bit, Flop],
    bit_drivers: dict[Bit, tuple[str, str, int]],
    reader_counts: dict[Bit, int],
) -> dict[Bit, Flop]:
    """Reverse index from a synchronous-reset mux's *data-leg* bit to
    the 1-bit flop the mux feeds (issue #304).

    ``if (rst) s2 <= 1'b0; else s2 <= s1;`` lowers, on the yosys
    frontend, to ``s1.Q → $mux → s2.D``. Walking a synchroniser chain
    by ``D`` bits alone stops at ``s1``: its ``Q`` is read by a mux, not
    a flop. This index answers "which flop sits behind that reset mux"
    so :func:`_sync_chain_depth` / :func:`_sync_chain_flops` can step
    over it, and :func:`_chain_has_inter_stage_comb` can tell it apart
    from a real gate wedged between the stages.

    Only what :func:`_constant_leg_reset_mux_data_bits` looks through is
    indexed — the reset muxes ``opt_dff`` folds (constant-leg muxes,
    chained ones of the same reset value included, each output read only
    by the next, rtl-buddy-cdc#390). An enable mux (other leg is the
    flop's own ``Q``) or a mux with a live other leg is not a reset and is
    not indexed, so it still breaks the chain and still counts as
    inter-stage comb.
    """
    out: dict[Bit, Flop] = {}
    for flop in d_bit_to_single_bit_flop.values():
        leg = _constant_leg_reset_mux_data_bits(
            flop, module, bit_drivers, reader_counts
        )
        if leg is None or not isinstance(leg[0], int):
            continue
        # A data bit shared by two reset muxes has two readers, so the
        # chain walkers reject it before consulting this index; keep
        # the first flop for determinism.
        out.setdefault(leg[0], flop)
    return out


def _packed_shift_register_depth(
    head: Flop,
    reader_counts: dict[Bit, int],
    module: Module | None = None,
    bit_drivers: dict[Bit, tuple[str, str, int]] | None = None,
) -> int | None:
    """Effective synchroniser depth when ``head`` is a *packed* shift
    register — a single multi-bit flop coded as ``q <= {q[N-2:0], d}``.

    A textbook N-FF synchroniser can be written either as N separate
    1-bit flops (``s0 <= d; s1 <= s0; …``) or as one ``reg [N-1:0]``
    that shifts (``s <= {s[N-2:0], d}``). After ``proc; flatten`` the
    second form lowers to a single multi-bit ``$dff`` whose stage-to-
    stage movement is *intra-cell* (``D[i] = Q[i-1]``). The plain
    flop→flop walk in :func:`_sync_chain_depth` sees no inter-cell
    D→Q hops, stops at the head, and returns depth 1 — a false CDC-001
    on every such instance (issue #264).

    This recognises the idiom structurally: a flop whose ``D`` vector
    is, lane for lane, either one of the flop's *own* ``Q`` bits (an
    internal shift tap, ``D[i] == Q[j]``) or — for exactly one lane —
    an external bit (the freshly sampled crossing signal). Following
    the per-lane shift from that single external input lane to the
    terminal tap yields the effective depth.

    A **synchronous reset** in the same ``always_ff`` puts a ``$mux``
    between the shift vector and ``D`` after ``proc`` (issue #301), so
    the lane-for-lane test is applied to the mux's data leg instead
    whenever ``module`` and ``bit_drivers`` are supplied and
    :func:`_constant_leg_reset_mux_data_bits` accepts the shape — the
    reset only forces the lanes to a constant and moves no data. Both
    polarities and any constant reset value qualify; an **enable** mux
    (the other leg is the flop's own ``Q``) and a mux whose other leg
    is any other live signal do not, and still read as depth 1.

    Returns ``None`` when ``head`` is not this shape, so the caller
    falls back to its depth-1 verdict. Non-matches include a genuine
    multi-bit **bus** crossing (≥ 2 external lanes, no self-feedback),
    a gray-coded counter (``D`` bits are comb-cell outputs, not raw
    ``Q`` bits), and an enabled register whose ``D`` is a mux output.

    The walk mirrors :func:`_sync_chain_depth`'s "exactly one reader"
    rule: an intermediate lane whose ``Q`` is read by anything other
    than the single follow-on shift lane ends the chain (the
    synchronised value is already in use). With a reset mux in front
    of ``D`` that single reader is the mux input rather than the flop's
    own ``D`` pin, which the count already handles — ``reader_counts``
    counts every input-pin site, mux legs included.
    """
    n = len(head.q)
    if n < 2 or len(head.d) != n:
        return None
    if not all(isinstance(b, int) for b in head.q):
        return None
    # The vector the lane-for-lane test runs against. Normally the
    # flop's own ``D``; with a synchronous reset it is the data leg of
    # the ``$mux`` ``proc`` left on ``D`` (#301). Looking through that
    # mux needs a driver map, so it only happens when the caller
    # supplies the module (``_sync_chain_depth`` always does).
    d_bits: tuple[Bit, ...] = tuple(head.d)
    if module is not None:
        if bit_drivers is None:
            bit_drivers = _bit_drivers(module)
        data_leg = _constant_leg_reset_mux_data_bits(
            head, module, bit_drivers, reader_counts
        )
        if data_leg is not None:
            d_bits = data_leg
    if not all(isinstance(b, int) for b in d_bits):
        return None
    # Lane index of each of the flop's own Q bits. Distinct bits only;
    # a repeated Q bit isn't a well-formed register and breaks the
    # per-lane shift assumption.
    q_index: dict[Bit, int] = {}
    for i, qb in enumerate(head.q):
        if qb in q_index:
            return None
        q_index[qb] = i
    # Per-lane successor: lane ``j`` shifts its old value into lane
    # ``i`` iff ``D[i] == Q[j]``. Lanes whose ``D`` is not one of the
    # flop's own ``Q`` bits are external inputs.
    succ: dict[int, int] = {}
    external_lanes: list[int] = []
    for i, db in enumerate(d_bits):
        j = q_index.get(db)
        if j is None:
            external_lanes.append(i)
            continue
        # Q[j] driving two different D lanes is a fanout, not a clean
        # linear shift register — bail rather than guess a depth.
        if j in succ:
            return None
        succ[j] = i
    # A packed shift-register synchroniser has exactly one freshly
    # sampled lane (the crossing bit). Zero means pure feedback; more
    # than one means an unrelated multi-input register (e.g. a bus).
    if len(external_lanes) != 1:
        return None
    depth = 1
    cur = external_lanes[0]
    visited = {cur}
    while True:
        # Intra-cell hop only extends the chain if this lane's output
        # feeds exactly the next shift lane and nothing else.
        if reader_counts.get(head.q[cur], 0) != 1:
            break
        nxt = succ.get(cur)
        if nxt is None or nxt in visited:
            break
        depth += 1
        visited.add(nxt)
        cur = nxt
    return depth if depth >= 2 else None


def _sync_chain_depth(
    module: Module,
    head: Flop,
    head_clock: str,
    domains: dict[str, str | None],
    reader_counts: dict[Bit, int] | None = None,
    *,
    d_bit_to_single_bit_flop: dict[Bit, Flop] | None = None,
    bit_drivers: dict[Bit, tuple[str, str, int]] | None = None,
    srst_mux_data_bit_to_single_bit_flop: dict[Bit, Flop] | None = None,
) -> int:
    """Length of the synchronizer chain that starts at ``head``.

    A chain extends to the next flop iff:

    - the head's Q bit has *exactly one* reader anywhere in the
      module (any extra reader — combinational, a module output port
      the stage is exported on, or otherwise — means the synchronized
      value is already in use; the chain ends; see
      :func:`_bit_reader_count`),
    - that reader is a 1-bit flop on its D pin in the same clock
      domain — either directly, or through that flop's constant-leg
      synchronous-reset ``$mux`` (#304): a sync reset is part of the
      flop, and the slang frontend folds the same source into an
      ``$sdff`` with no mux at all.

    Returns the count of dst-domain flops *including* ``head``. Callers
    typically check ``depth >= 2``.

    When ``d_bit_to_single_bit_flop`` is supplied (from
    :class:`_RuleContext`), the chain extension step is an O(1) dict
    lookup instead of an O(N) ``find_flops`` scan. The argument is
    optional so callers that haven't built a context still work
    (the lazy-build path in each rule when ``ctx=None``).
    ``bit_drivers`` is the same deal for the packed shift-register
    recogniser's synchronous-reset mux look-through (#301), and
    ``srst_mux_data_bit_to_single_bit_flop`` for the separate-flop
    one (#304): supplied from the context when there is one, rebuilt
    on demand otherwise.
    """
    if reader_counts is None:
        reader_counts = _bit_reader_count(module)
    if d_bit_to_single_bit_flop is None:
        d_bit_to_single_bit_flop = {
            f.d[0]: f
            for f in find_flops(module)
            if len(f.d) == 1 and isinstance(f.d[0], int)
        }
    if srst_mux_data_bit_to_single_bit_flop is None:
        if bit_drivers is None:
            bit_drivers = _bit_drivers(module)
        srst_mux_data_bit_to_single_bit_flop = _srst_mux_data_bit_to_single_bit_flop(
            module, d_bit_to_single_bit_flop, bit_drivers, reader_counts
        )

    depth = 1
    current = head
    visited = {current.cell.name}
    while True:
        # 1-bit chains only at this stage — multi-bit syncs are bus
        # crossings, handled by a separate rule.
        if len(current.q) != 1 or len(current.q) != len(current.d):
            # …unless the multi-bit head is a *packed* shift-register
            # synchroniser (``q <= {q[N-2:0], d}``), where the whole
            # chain lives intra-cell. Recognise that idiom and return
            # its effective depth instead of the false depth-1 (#264).
            if current is head:
                packed = _packed_shift_register_depth(
                    current, reader_counts, module, bit_drivers
                )
                if packed is not None:
                    return packed
            break
        next_q = current.q[0]
        if not isinstance(next_q, int):
            break
        # If the bit is consumed by anything other than a single follow-
        # on flop D pin, the chain ends here (the value is "in use").
        if reader_counts.get(next_q, 0) != 1:
            break
        nxt = d_bit_to_single_bit_flop.get(next_q)
        if nxt is None:
            # The single reader may be the next stage's synchronous-
            # reset mux rather than its D pin (#304).
            nxt = srst_mux_data_bit_to_single_bit_flop.get(next_q)
        if nxt is None or nxt.cell.name in visited:
            break
        if domains.get(nxt.cell.name) != head_clock:
            break
        depth += 1
        visited.add(nxt.cell.name)
        current = nxt
    return depth


def _effective_sync_chain_depth(
    module: Module,
    dst_flop: Flop,
    dst_clock: str,
    ctx: _RuleContext,
) -> int:
    """Synchroniser depth at ``dst_flop``, boundary sinks included (#261).

    For an ordinary flop this is plain :func:`_sync_chain_depth`. For the
    **virtual sink** a summarised blackbox input pin becomes
    (``domain._boundary_sink_flops``) the structural walk is blind: the
    synthetic flop has an empty ``Q``, so the chain can never extend and
    the answer is always 1 — which is why an abstracted single-bit input
    used to fire CDC-001 unconditionally even when the IP synchronises it
    properly (§4.9's over-report).

    When the compositional pass (:mod:`rtl_buddy_cdc.compositional`) has
    *proven* a chain inside the block, its depth is published in
    ``ctx.boundary_sync_depth`` and returned here, so CDC-001 goes quiet
    exactly where the flattened design would be quiet and CDC-002 still
    fires when the proven depth is below the site requirement. Absent
    entry (a stub blackbox, or a port whose proof failed) falls back to
    the structural answer — the conservative default stands.

    A chain that crosses the boundary is measured whole
    (rtl-buddy-cdc#405): parent stages whose last ``Q`` feeds nothing but
    a boundary sink in the same clock add the depth proven behind it, and
    a proven chain whose last stage drives an output of the block
    (``ctx.boundary_chain_exits``) carries on through the parent stages
    hung on that output. Both joins apply the one-reader, same-clock test
    every link of :func:`_sync_chain_depth` passes, so the total is the
    depth a flat walk of the same design finds.
    """
    return _joined_chain_depth(module, dst_flop, dst_clock, ctx, frozenset())


def _joined_chain_depth(
    module: Module,
    head: Flop,
    clock: str,
    ctx: _RuleContext,
    seen: frozenset[str],
) -> int:
    """:func:`_effective_sync_chain_depth`; ``seen`` holds the boundary
    sinks already joined, so a loop through a block cannot recurse."""
    proven = ctx.boundary_sync_depth.get(head.cell.name)
    if proven is not None:
        return proven + _depth_after_exit(module, head.cell.name, clock, ctx, seen)
    depth = _sync_chain_depth(
        module,
        head,
        clock,
        ctx.domains,
        ctx.reader_counts,
        d_bit_to_single_bit_flop=ctx.d_bit_to_single_bit_flop,
        bit_drivers=ctx.bit_drivers,
        srst_mux_data_bit_to_single_bit_flop=ctx.srst_mux_data_bit_to_single_bit_flop,
    )
    if not ctx.boundary_sync_depth:
        return depth
    chain = _sync_chain_flops(
        module,
        head,
        clock,
        ctx.domains,
        ctx.reader_counts,
        ctx.d_bit_to_single_bit_flop,
        ctx.srst_mux_data_bit_to_single_bit_flop,
    )
    tail = chain[-1]
    if len(chain) != depth or len(tail.q) != 1 or len(tail.d) != 1:
        return depth
    sink = ctx.boundary_sink_by_bit.get(tail.q[0])
    if (
        sink is None
        or sink in seen
        or sink in ctx.boundary_sink_comb_hops
        or ctx.reader_counts.get(tail.q[0], 0) != 1
        or ctx.boundary_sink_clocks.get(sink) != clock
    ):
        return depth
    seen = seen | {sink}
    return (
        depth
        + ctx.boundary_sync_depth[sink]
        + _depth_after_exit(module, sink, clock, ctx, seen)
    )


def _depth_after_exit(
    module: Module,
    sink: str,
    clock: str,
    ctx: _RuleContext,
    seen: frozenset[str],
) -> int:
    """Parent stages that carry on the chain proven behind ``sink``."""
    bit = ctx.boundary_chain_exits.get(sink)
    if bit is None or ctx.reader_counts.get(bit, 0) != 1:
        return 0
    nxt = ctx.d_bit_to_single_bit_flop.get(bit)
    if nxt is None:
        nxt = ctx.srst_mux_data_bit_to_single_bit_flop.get(bit)
    if nxt is None or ctx.domains.get(nxt.cell.name) != clock:
        return 0
    return _joined_chain_depth(module, nxt, clock, ctx, seen | {sink})


def _joined_chain_stages(
    module: Module,
    head: Flop,
    clock: str,
    ctx: _RuleContext,
    seen: frozenset[str] = frozenset(),
) -> list[tuple[str, int]]:
    """The stages of the chain from ``head``, each with its clock edge.

    :func:`_sync_chain_flops` joined across abstracted blocks exactly as
    :func:`_joined_chain_depth` joins the depth (rtl-buddy-cdc#405), the
    stages inside a block taken from its proven chain. A sink whose chain
    was not proven stage by stage ends the list.
    """
    sink_stages = ctx.boundary_chain_stages.get(head.cell.name)
    if sink_stages is not None:
        return list(sink_stages) + _stages_after_exit(
            module, head.cell.name, clock, ctx, seen
        )
    chain = _sync_chain_flops(
        module,
        head,
        clock,
        ctx.domains,
        ctx.reader_counts,
        ctx.d_bit_to_single_bit_flop,
        ctx.srst_mux_data_bit_to_single_bit_flop,
    )
    stages = [(f.name, _clk_polarity(f)) for f in chain]
    tail = chain[-1]
    if not ctx.boundary_chain_stages or len(tail.q) != 1:
        return stages
    sink = ctx.boundary_sink_by_bit.get(tail.q[0])
    if (
        sink is None
        or sink in seen
        or sink not in ctx.boundary_chain_stages
        or sink in ctx.boundary_sink_comb_hops
        or ctx.reader_counts.get(tail.q[0], 0) != 1
        or ctx.boundary_sink_clocks.get(sink) != clock
    ):
        return stages
    return (
        stages
        + list(ctx.boundary_chain_stages[sink])
        + _stages_after_exit(module, sink, clock, ctx, seen | {sink})
    )


def _stages_after_exit(
    module: Module,
    sink: str,
    clock: str,
    ctx: _RuleContext,
    seen: frozenset[str],
) -> list[tuple[str, int]]:
    """Parent stages that carry on the chain proven behind ``sink``."""
    bit = ctx.boundary_chain_exits.get(sink)
    if bit is None or ctx.reader_counts.get(bit, 0) != 1:
        return []
    nxt = ctx.d_bit_to_single_bit_flop.get(bit)
    if nxt is None:
        nxt = ctx.srst_mux_data_bit_to_single_bit_flop.get(bit)
    if nxt is None or ctx.domains.get(nxt.cell.name) != clock:
        return []
    return _joined_chain_stages(module, nxt, clock, ctx, seen | {sink})


def _sync_chain_flops(
    module: Module,
    head: Flop,
    head_clock: str,
    domains: dict[str, str | None],
    reader_counts: dict[Bit, int],
    d_bit_to_single_bit_flop: dict[Bit, Flop],
    srst_mux_data_bit_to_single_bit_flop: dict[Bit, Flop] | None = None,
) -> tuple[Flop, ...]:
    """Same walk as :func:`_sync_chain_depth` but returns the ordered
    list of chain flops (starting at ``head``).

    Phase-2 of CDC-005 needs the terminal flop's Q to start the
    forward-cone walk for the reconvergence filter; this helper is
    the shared truth between "how long is the chain" and "what's the
    chain's tail". It steps over a stage's constant-leg synchronous-
    reset ``$mux`` the same way (#304); pass the context's index, or
    leave it ``None`` to rebuild on demand.
    """
    if srst_mux_data_bit_to_single_bit_flop is None:
        srst_mux_data_bit_to_single_bit_flop = _srst_mux_data_bit_to_single_bit_flop(
            module, d_bit_to_single_bit_flop, _bit_drivers(module), reader_counts
        )
    out: list[Flop] = [head]
    current = head
    visited = {current.cell.name}
    while True:
        if len(current.q) != 1 or len(current.q) != len(current.d):
            break
        next_q = current.q[0]
        if not isinstance(next_q, int):
            break
        if reader_counts.get(next_q, 0) != 1:
            break
        nxt = d_bit_to_single_bit_flop.get(next_q)
        if nxt is None:
            nxt = srst_mux_data_bit_to_single_bit_flop.get(next_q)
        if nxt is None or nxt.cell.name in visited:
            break
        if domains.get(nxt.cell.name) != head_clock:
            break
        out.append(nxt)
        visited.add(nxt.cell.name)
        current = nxt
    return tuple(out)


def _inter_stage_comb_name(head: Flop, ctx: _RuleContext) -> str | None:
    """The stage a comb cell after ``head`` feeds, abstracted blocks included.

    :func:`_chain_has_inter_stage_comb`, plus the two shapes a boundary
    hides (rtl-buddy-cdc#405): ``head`` is a block's input pin whose
    depth-1 first stage feeds a comb cell into the next stage (the block
    publishes it), or ``head``'s ``Q`` feeds nothing but a block pin that
    reaches its first stage through one comb cell.
    """
    inside = ctx.boundary_inter_stage.get(head.cell.name)
    if inside is not None:
        return inside
    nxt = _chain_has_inter_stage_comb(head, ctx)
    if nxt is not None:
        return nxt.name
    if not ctx.boundary_sink_comb_hops or len(head.q) != 1:
        return None
    sink = ctx.boundary_sink_by_bit.get(head.q[0])
    if (
        sink is None
        or ctx.boundary_sink_comb_hops.get(sink) != 1
        or ctx.reader_counts.get(head.q[0], 0) != 1
        or ctx.boundary_sink_clocks.get(sink) != ctx.domains.get(head.cell.name)
    ):
        return None
    stages = ctx.boundary_chain_stages.get(sink)
    return stages[0][0] if stages else sink


def _chain_has_inter_stage_comb(head: Flop, ctx: _RuleContext) -> Flop | None:
    """Detect a comb cell *between* sync stages — i.e. ``head.Q`` feeds
    a combinational cell whose output drives a flop in ``head``'s own
    clock domain.

    This is the structural shape CDC-014 fires on and the trigger
    condition for CDC-001's deferral: when ``_sync_chain_depth`` says
    "depth = 1" but a follow-on flop *does* exist behind a gate, the
    "no second-stage synchronizer" message would mislead the user.

    Bounded to a single comb hop. Walking deeper would entangle with
    CDC-005's reconvergent-fanout filter; this is the load-bearing
    case (gate immediately following the first stage) and the only
    one whose framing is unambiguously sync-chain-related.

    A constant-leg synchronous-reset ``$mux`` on the follow-on flop's
    ``D`` is *not* a comb cell for this purpose (#304): the yosys
    frontend leaves it un-folded after ``proc`` while slang emits an
    ``$sdff``, and CDC-014 must reach the same verdict on both.

    Returns the downstream flop if the pattern matches, else ``None``.
    """
    if len(head.q) != 1:
        return None
    head_q = head.q[0]
    if not isinstance(head_q, int):
        return None
    head_clock = ctx.domains.get(head.cell.name)
    if head_clock is None:
        return None
    for cell_name, _port_name, _idx in ctx.bit_consumers.get(head_q, ()):
        cell = ctx.module.cells.get(cell_name)
        if cell is None:
            continue
        # Skip flop cells — that's a direct chain extension, handled
        # by _sync_chain_depth, not the inter-stage-comb pattern.
        if is_ff_cell(cell.type):
            continue
        # Walk the comb cell's Y output forward one hop.
        for yb in cell.connections.get("Y", ()):
            if not isinstance(yb, int):
                continue
            nxt = ctx.d_bit_to_single_bit_flop.get(yb)
            if nxt is None:
                continue
            if nxt.cell.name == head.cell.name:
                continue
            if ctx.domains.get(nxt.cell.name) != head_clock:
                continue
            # The next stage's own synchronous-reset mux is part of
            # that flop, not a gate between the stages (#304) — the
            # chain walker steps over it and the slang frontend never
            # emits it. An enable mux or a live other leg is not
            # indexed and still counts.
            behind = ctx.srst_mux_data_bit_to_single_bit_flop.get(head_q)
            if behind is not None and behind.cell.name == nxt.cell.name:
                continue
            return nxt
    return None


def _carries_synchronised_control(
    module: Module,
    flop: Flop,
    src_clock: str,
    dst_clock: str,
    ctx: _RuleContext,
    *,
    max_hops: int = 8,
) -> bool:
    """``flop`` holds a properly synchronised ``src_clock`` control
    (rtl-buddy-cdc#368): it sits past the first stage on a straight line
    of single-bit ``dst_clock`` flops whose first stage samples a
    ``src_clock`` flop's ``Q`` directly, and the synchroniser chain at
    the head of that line (:func:`_sync_chain_flops`) is at least two
    stages deep. ``flop`` is then a chain stage after the first, or a
    plain delay of one (the ``s3`` of an ``s2 ^ s3`` edge detector).

    The line is walked back from ``flop`` along ``Q → D`` links,
    stepping over each flop's own local synchronous-reset mux as the
    chain walk does. A first stage (possibly metastable), a line whose
    first stage is read twice (no synchroniser), a line from another
    domain, a head fed through logic or a multi-bit flop all answer
    ``False``.
    """
    if ctx.domains.get(flop.cell.name) != dst_clock:
        return False
    cur = flop
    head: Flop | None = None
    for _ in range(max_hops):
        if len(cur.d) != 1 or len(cur.q) != 1:
            return False
        leg = _own_srst_data_leg(
            module, cur, dst_clock, ctx.domains, ctx.bit_drivers, ctx.reader_counts
        )
        d_bit = leg[0] if leg is not None else cur.d[0]
        drv = ctx.bit_drivers.get(d_bit) if isinstance(d_bit, int) else None
        if drv is None or drv[1] != "Q":
            return False
        prev_dom = ctx.domains.get(drv[0])
        if prev_dom == src_clock:
            head = cur
            break
        if prev_dom != dst_clock:
            return False
        prev_d = module.cells[drv[0]].connections.get("D", ())
        prev = ctx.d_bit_to_single_bit_flop.get(prev_d[0]) if len(prev_d) == 1 else None
        if prev is None or tuple(prev.q) != (d_bit,):
            return False
        cur = prev
    if head is None or head is flop:
        return False
    chain = _sync_chain_flops(
        module,
        head,
        dst_clock,
        ctx.domains,
        ctx.reader_counts,
        ctx.d_bit_to_single_bit_flop,
        ctx.srst_mux_data_bit_to_single_bit_flop,
    )
    return len(chain) >= 2


def _source_reaches(
    module: Module,
    c: Crossing,
    bits: tuple[Bit, ...],
    drivers: dict[Bit, tuple[str, str, int]],
) -> bool:
    """Whether ``c``'s source (its flop's ``Q``, its port, its boundary
    port) reaches any of ``bits`` through combinational cells: a backward
    walk from ``bits`` that stops at flop / latch outputs and at undriven
    bits. Unbounded; each cell is expanded once."""
    if c.src_flop is not None:
        sources = set(c.src_flop.q)
    elif c.src_port is not None and c.src_port in module.ports:
        sources = set(module.ports[c.src_port].bits)
    elif c.src_boundary is not None and c.src_boundary[0] in module.cells:
        inst, port = c.src_boundary
        sources = set(module.cells[inst].connections.get(port, ()))
    else:
        return False
    seen: set[Bit] = set()
    expanded: set[str] = set()
    stack = [b for b in bits if isinstance(b, int)]
    while stack:
        bit = stack.pop()
        if bit in seen:
            continue
        seen.add(bit)
        if bit in sources:
            return True
        drv = drivers.get(bit)
        if drv is None or drv[1] == "Q" or drv[0] in expanded:
            continue
        expanded.add(drv[0])
        cell = module.cells[drv[0]]
        for pin, pin_bits in cell.connections.items():
            if pin in _OUTPUT_PINS or cell.is_output_pin(pin):
                continue
            stack.extend(b for b in pin_bits if isinstance(b, int))
    return False


def _single_bit_handshake_capture(
    module: Module,
    c: Crossing,
    ctx: _RuleContext,
    flops_by_name: dict[str, Flop] | None = None,
    fanin_cache: dict[str, set[str]] | None = None,
) -> Literal["handshake", "open"] | None:
    """Single-bit crossing captured like a gated bus (rtl-buddy-cdc#368).

    ``"handshake"`` when all of the following hold, ``"open"`` when only
    the last fails, ``None`` otherwise:

    1. The destination captures only under a dst-domain enable — the
       gated-bus test (:func:`_gated_capture_fanin`, which
       :func:`_is_gated_bus_crossing` runs for CDC-004) with the hold
       required: an ``EN`` pin (``$dffe`` / ``$_DFFE_*`` …) or a mux on
       ``D`` whose other leg is the flop's own ``Q``. A constant or
       port-only enable, a foreign-domain flop in the enable, a reset
       mux or a data-select mux is not a gate. Nor is the enable a gate
       for a crossing that also reaches the flop through a synchronous
       reset outside it (rtl-buddy-cdc#394, :func:`_gated_capture`): the
       ``SRST`` of an ``$sdffe`` (reset over enable), or the reset mux in
       front of the hold mux in the ``proc`` form. An ``$sdffce`` resets
       only while enabled, so a crossing through its ``SRST`` is gated.
    2. That enable is derived only from a properly synchronised control
       from the crossing's *own* source domain: *every* flop in its
       fanin is a stage past the first of a depth >= 2 single-bit
       synchroniser whose first stage samples a ``c.src_clock`` flop,
       or a delay of one (:func:`_carries_synchronised_control`). A
       free-running dst enable, a single-stage capture or a control
       synchronised from a third domain does not qualify, and neither
       does an enable that mixes one of them in (``edge | free_run``
       would sample the source between transfers). An enable qualified
       by an unrelated dst register (``edge & mode``) is rejected too;
       the narrower test keeps CDC-001 conservative.
    3. The source holds the bit until the destination has sampled it: a
       synced-back acknowledge reaches the source register's
       neighbourhood (:func:`_has_dst_to_src_feedback`, the test CDC-012
       applies to a gated bus). A port-sourced crossing cannot show
       this.

    CDC-001 accepts ``"handshake"`` only. For a bus, an open-loop gated
    crossing is CDC-012's (warning); a single bit has no such rule, so
    ``"open"`` stays CDC-001 with a message naming the missing
    acknowledge — one bit captured from a source that may change at any
    time is still a single-flop metastability hazard.

    ``flops_by_name`` / ``fanin_cache`` are per-run caches; a caller
    checking many crossings should pass them (CDC-001 does). Without
    them the name index is built only once the gated test has passed.
    """
    if c.width != 1:
        return None
    gate = _gated_capture(
        module,
        c,
        ctx.domains,
        ctx.bit_drivers,
        require_hold=True,
        reader_counts=ctx.reader_counts,
    )
    if gate is None:
        return None
    fanin, ungated_resets = gate
    if ungated_resets and _source_reaches(module, c, ungated_resets, ctx.bit_drivers):
        # The crossing arrives through a synchronous reset the enable
        # does not gate (rtl-buddy-cdc#394): the destination samples it
        # on any edge, so it is no gated capture.
        return None
    if flops_by_name is None:
        flops_by_name = {f.cell.name: f for f in ctx.flops}
    if not all(
        name in flops_by_name
        and _carries_synchronised_control(
            module, flops_by_name[name], c.src_clock, c.dst_clock, ctx
        )
        for name in sorted(fanin)
    ):
        return None
    if c.src_flop is not None and _has_dst_to_src_feedback(
        module,
        c,
        ctx.domains,
        ctx.bit_drivers,
        flops_by_name,
        fanin_cache=fanin_cache,
    ):
        return "handshake"
    return "open"


# --- rules ------------------------------------------------------------------


def check_cdc_001(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-001 — Unsynchronized control crossing.

    A single-bit register-to-register CDC where the destination flop has
    no follow-on synchronizer flop in the same domain. This is the
    classic "metastability bug": the source-domain signal lands on a
    single flop and is then used directly, with no second stage to
    filter metastable values.

    Multi-bit (bus) crossings deliberately bypass this check — their
    correctness pattern is gating or gray-coding, handled by CDC-004.

    A single bit captured the way a gated bus is — only under an enable
    synchronised from its own source domain, from a source that holds it
    until a synced-back acknowledge — is a qualified crossing, not an
    unsynchronised one, and is accepted (rtl-buddy-cdc#368; see
    :func:`_single_bit_handshake_capture`). The same capture without the
    acknowledge still fires, with a message naming the open loop.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []
    flops_by_name: dict[str, Flop] | None = None
    fanin_cache: dict[str, set[str]] = {}

    for c in crossings:
        if c.width != 1:
            continue
        if c.src_clock == UNCONSTRAINED_SENTINEL:
            continue  # CDC-011 owns crossings from unconstrained ports
        if c.dst_flop.cell.name in ctx.user_syncs:
            continue  # user vouches for the synchronizer shape
        if c.dst_flop.cell.name in ctx.user_handshakes:
            continue  # (* cdc_handshake *) — single capture under dst_valid is intended (#247)
        if c.src_flop is not None and c.src_flop.cell.name in ctx.user_statics:
            continue  # source is (* cdc_static *) — held constant, no metastability
        depth = _effective_sync_chain_depth(module, c.dst_flop, c.dst_clock, ctx)
        if depth < 2:
            # Defer to CDC-014 when a follow-on flop *is* present but
            # behind a comb cell — the message "no second-stage" would
            # mislead the user into adding a stage they already have.
            if _inter_stage_comb_name(c.dst_flop, ctx) is not None:
                continue
            if flops_by_name is None:
                flops_by_name = {f.cell.name: f for f in ctx.flops}
            gated = _single_bit_handshake_capture(
                module, c, ctx, flops_by_name, fanin_cache
            )
            if gated == "handshake":
                continue  # qualified: synced enable + held source (#368)
            src_desc = (
                f"flop {c.src_flop.name}" if c.src_flop is not None else c.src_name
            )
            if gated == "open":
                detail = (
                    f"captures only under an enable synchronised from "
                    f"{c.src_clock}, but nothing holds the source until the "
                    f"destination has sampled it (no synchronised-back "
                    f"acknowledge); add the acknowledge or a second-stage "
                    f"synchronizer (chain depth = {depth})"
                )
            else:
                detail = f"has no second-stage synchronizer (chain depth = {depth})"
            violations.append(
                Violation(
                    rule_id="CDC-001",
                    severity="error",
                    message=(
                        f"unsynchronized control crossing "
                        f"{c.src_clock} → {c.dst_clock} "
                        f"(src: {src_desc}): destination flop "
                        f"{c.dst_flop.name} {detail}"
                    ),
                    crossing=c,
                    cell_name=c.dst_flop.cell.name,
                )
            )
    return violations


def check_cdc_002(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    required_depth: int = 2,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-002 — Insufficient synchronizer depth.

    Fires when a control crossing has a synchronizer chain present
    (depth >= 2, so CDC-001 is satisfied) but shorter than the
    site-required minimum. The default ``required_depth`` of 2 keeps
    this rule silent unless a project explicitly raises the bar (e.g.
    3 stages for high-speed/low-MTBF designs).
    """
    if required_depth <= 2:
        return []
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []

    for c in crossings:
        if c.width != 1:
            continue
        if c.src_clock == UNCONSTRAINED_SENTINEL:
            continue  # CDC-011 owns crossings from unconstrained ports
        if c.dst_flop.cell.name in ctx.user_syncs:
            continue
        if c.src_flop is not None and c.src_flop.cell.name in ctx.user_statics:
            continue  # source is (* cdc_static *) — held constant, no metastability
        depth = _effective_sync_chain_depth(module, c.dst_flop, c.dst_clock, ctx)
        if 2 <= depth < required_depth:
            violations.append(
                Violation(
                    rule_id="CDC-002",
                    severity="warning",
                    message=(
                        f"insufficient synchronizer depth on "
                        f"{c.src_clock} → {c.dst_clock} crossing: "
                        f"found {depth} flop(s), required >= {required_depth} "
                        f"(dst flop: {c.dst_flop.name})"
                    ),
                    crossing=c,
                    cell_name=c.dst_flop.cell.name,
                )
            )
    return violations


def _crossing_enters_through_reset_mux_only(
    module: Module,
    c: Crossing,
    ctx: _RuleContext,
) -> bool:
    """True when the *only* cell between ``c``'s source flop and the
    destination flop's ``D`` is that flop's synchronous-reset ``$mux``.

    A synchronous reset is part of the destination flop, not logic on
    the crossing path: the yosys frontend only leaves it visible as a
    separate ``$mux`` because ``proc`` alone doesn't fold it, while the
    slang frontend emits an ``$sdff`` whose ``D`` is the data leg
    directly (CHANGELOG #86). Without this, the two frontends disagree
    on the same source — slang silent, yosys reporting a CDC-003
    "combinational logic on the way to a synchronizer" (#301).

    The glitch hazard CDC-003 exists for needs *two* source-domain
    signals combined by a gate. Here the mux's other leg is a constant
    and its select is the destination-domain reset, so the crossing bit
    reaches ``D`` unmixed. Any *extra* cell on the path means the source
    bit is no longer a bare data-leg lane and the rule still fires.
    """
    if c.src_flop is None:
        return False
    data_leg = _constant_leg_reset_mux_data_bits(
        c.dst_flop, module, ctx.bit_drivers, ctx.reader_counts
    )
    if data_leg is None:
        return False
    return any(qb in data_leg for qb in c.src_flop.q if isinstance(qb, int))


def check_cdc_003(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-003 — Combinational logic on the way to a synchronizer.

    Fires when a single-bit crossing reaches a destination synchronizer
    (chain depth >= 2, so CDC-001/-002 don't already cover it) but the
    path from the source flop to the synchronizer's first stage passes
    through one or more combinational cells (``min_hops >= 1``).

    The classic failure mode: two source-domain flops are combined by a
    gate (AND/OR/MUX) and the gate output is sampled by the
    synchronizer. The two source flops can transition on different src
    clock cycles, producing a glitch on the gate output that a 2FF
    synchronizer cannot reliably filter — the destination may sample
    a transient value that never existed as a real source state.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []

    for c in crossings:
        if c.width != 1:
            continue
        # Comb cells between the launching register and an abstracted
        # block's output pin are on the path a flat walk counts
        # (rtl-buddy-cdc#405).
        inside = ctx.boundary_sink_comb_hops.get(c.dst_flop.cell.name, 0)
        src_names = [c.src_name]
        if c.src_boundary is not None:
            src = ctx.boundary_source_by_label.get(".".join(c.src_boundary))
            if src is not None and src.width == 1 and src.comb_hops:
                inside += src.comb_hops
                # One finding per register behind the gate, as flat.
                src_names = list(src.launchers) or src_names
        hops = c.min_hops + inside
        if hops < 1:
            continue
        if c.is_port_sourced:
            # CDC-006 already covers comb logic from a top-level port
            # to a synchronizer; don't double-fire.
            continue
        if c.dst_flop.cell.name in ctx.user_syncs:
            continue
        if c.src_flop is not None and c.src_flop.cell.name in ctx.user_statics:
            continue  # source is (* cdc_static *) — held constant, no metastability
        if not inside and _crossing_enters_through_reset_mux_only(module, c, ctx):
            # The only cell on the path is the destination flop's own
            # synchronous-reset mux (#301) — part of the flop, not
            # logic combining two source-domain signals. See the
            # helper's docstring for the frontend-parity argument.
            continue
        depth = _effective_sync_chain_depth(module, c.dst_flop, c.dst_clock, ctx)
        if depth < 2:
            # CDC-001 covers this crossing already; don't double-fire.
            continue
        violations.extend(
            Violation(
                rule_id="CDC-003",
                severity="error",
                message=(
                    f"combinational logic between source flop and "
                    f"synchronizer on {c.src_clock} → {c.dst_clock} "
                    f"crossing: {hops} cell(s) on path "
                    f"(src: {src_name}, "
                    f"sync first stage: {c.dst_flop.name})"
                ),
                crossing=c,
                cell_name=c.dst_flop.cell.name,
            )
            for src_name in src_names
        )
    return violations


# Single-input cells that pass each input bit through to the
# corresponding output bit (modulo polarity). Used by the CDC-004
# gating-shape detector to walk back from the destination flop's
# ``D`` pin to the originating mux through Yosys-inserted fanout
# buffers. Polarity is irrelevant because we're only locating the
# origin cell, not preserving signal value. Kept as a small local
# constant rather than reusing ``domain._BUFFER_TYPES`` because that
# set also includes reduce-style cells (``$reduce_bool``,
# ``$logic_not``) that aren't bit-aligned passthroughs on buses.
_BUS_BUFFER_TYPES: frozenset[str] = frozenset(
    {"$not", "$buf", "$pos", "$_BUF_", "$_NOT_"}
)
# Maximum number of transparent buffers tolerated between the gating
# mux and the destination flop's ``D`` pin. Two covers the realistic
# Yosys-inserted buffer count (typically zero or one); deeper chains
# are unusual and stay flagged so users get a review nudge.
_GATING_BUF_BUDGET = 2


def _trace_through_bus_buffers(
    module: Module,
    bit: Bit,
    drivers: dict[Bit, tuple[str, str, int]],
    max_hops: int = _GATING_BUF_BUDGET,
) -> tuple[str, str, int] | None:
    """Return the driver of ``bit`` after stepping through up to
    ``max_hops`` transparent single-input buffers.

    A "transparent" cell here is one of :data:`_BUS_BUFFER_TYPES`
    whose ``A`` input is bit-aligned with its ``Y`` output (same
    width, bit *i* of A produces bit *i* of Y). When the chain
    exceeds the budget, the function returns the last buffer's
    driver so the caller's cell-type check still runs and rejects
    cleanly — the originating mux is then one more hop away than
    we accept.
    """
    cur_bit: Bit = bit
    hops = 0
    while True:
        drv = drivers.get(cur_bit) if isinstance(cur_bit, int) else None
        if drv is None:
            return None
        cell_name, _port, idx = drv
        cell = module.cells[cell_name]
        if cell.type not in _BUS_BUFFER_TYPES:
            return drv
        if hops >= max_hops:
            return drv
        a_bits = cell.connections.get("A", ())
        y_bits = cell.connections.get("Y", ())
        if len(a_bits) != len(y_bits) or idx >= len(a_bits):
            return drv
        nxt = a_bits[idx]
        if not isinstance(nxt, int):
            return drv
        cur_bit = nxt
        hops += 1


def _is_gated_bus_crossing(
    module: Module,
    crossing: Crossing,
    domains: dict[str, str | None],
    drivers: dict[Bit, tuple[str, str, int]],
    reader_counts: dict[Bit, int] | None = None,
) -> bool:
    """Heuristic: the bus crossing is properly gated by a dst-domain
    handshake (so CDC-004 should not fire).

    Two shapes are accepted; both reduce to the same correctness
    argument — the destination only latches the bus when a dst-domain
    control signal allows it, so mid-flight values aren't captured:

    - **Mux-on-D**: the cell driving the destination flop's ``D`` is
      a ``$mux`` whose ``S`` (select) fanin sits entirely in the dst
      clock domain (the golden ``ip_cdc_handshake`` shape). Up to
      :data:`_GATING_BUF_BUDGET` transparent fanout buffers between
      the mux and ``D`` are tolerated — Yosys routinely inserts them
      after the flatten/opt passes.
    - **Dffe-EN**: the destination cell is itself a flop-with-enable
      from :data:`flops.FF_CELL_TYPES` (``$dffe`` / ``$sdffe`` /
      ``$adffe`` / etc., or gate-level ``$_DFFE_*`` …) whose enable pin
      (``EN`` / ``E``, per :func:`flops.flop_enable_pin`) fans in only
      from dst-domain flops. That's the "load on synced enable" idiom.

    The destination flop's own synchronous reset (a constant-leg
    ``$mux`` selected from the destination domain,
    :func:`_own_srst_data_leg`) is not a gate: it is looked through and
    the test runs on its data leg (rtl-buddy-cdc#376), as it does on the
    ``$sdff`` that ``opt_dff`` folds it into.

    A more rigorous check would also verify that the mux's
    hold-input is the destination flop's own ``Q`` (proper feedback
    hold), but we leave that as a follow-up for buses — the current
    shape catches the bus crossing patterns we care about without
    false-positives on the golden fixture. The single-bit acceptance
    (:func:`_single_bit_handshake_capture`) runs the same test with
    that hold requirement (``require_hold``).

    ``reader_counts`` is the rule context's map; rule callers pass it so
    the reset look-through does not rescan the module per crossing.
    """
    return (
        _gated_capture_fanin(
            module, crossing, domains, drivers, reader_counts=reader_counts
        )
        is not None
    )


def _gated_into_boundary(c: Crossing, ctx: _RuleContext) -> bool:
    """Is ``c`` a bus into an abstracted block's input pin whose every
    capture inside loads under a destination-domain enable
    (:attr:`PinFacts.gated`, rtl-buddy-cdc#408) — the shape
    :func:`_is_gated_bus_crossing` accepts on a flop it can see?"""
    if c.dst_boundary is None:
        return False
    facts = ctx.boundary_pin_facts.get(".".join(c.dst_boundary))
    return facts is not None and facts.gated


def _gated_capture_fanin(
    module: Module,
    crossing: Crossing,
    domains: dict[str, str | None],
    drivers: dict[Bit, tuple[str, str, int]],
    *,
    require_hold: bool = False,
    reader_counts: dict[Bit, int] | None = None,
) -> set[str] | None:
    """The gated-capture test behind :func:`_is_gated_bus_crossing`:
    the flops the destination's enable (``EN`` pin, or the gating mux's
    ``S``) fans in from when the capture is gated, else ``None``. The
    set is non-empty and every member is in the destination domain — a
    constant or port-only enable, or one with a flop of any other
    domain, is not a gate.

    ``require_hold`` (the single-bit acceptance, rtl-buddy-cdc#368)
    narrows the mux form to a real *hold* mux: the mux drives ``D``
    directly (no buffer, so no inverting ``$not``) and one of its legs
    is the destination flop's own ``Q``, lane for lane. A mux that
    selects between two data sources, or a synchronous-reset mux
    (constant other leg), samples on every edge and is not a gate. The
    flop's own synchronous reset may sit in front of that hold mux
    (``if (rst) q <= 0; else if (en) q <= d;`` after ``proc``) when it
    is the shape :func:`_constant_leg_reset_mux_data_bits` accepts
    (:func:`_own_srst_data_leg`). The ``EN`` form is a hold by
    construction and is unchanged.
    """
    gate = _gated_capture(
        module,
        crossing,
        domains,
        drivers,
        require_hold=require_hold,
        reader_counts=reader_counts,
    )
    return gate[0] if gate is not None else None


def _gated_capture(
    module: Module,
    crossing: Crossing,
    domains: dict[str, str | None],
    drivers: dict[Bit, tuple[str, str, int]],
    *,
    require_hold: bool = False,
    reader_counts: dict[Bit, int] | None = None,
) -> tuple[set[str], tuple[Bit, ...]] | None:
    """:func:`_gated_capture_fanin` plus the selects of the destination's
    synchronous resets that act *outside* the gate it found
    (rtl-buddy-cdc#394): a signal reaching the flop through one of them
    is sampled on every edge the reset is asserted on, whatever the
    gate says.

    - With the ``EN`` pin as the gate: the ``SRST`` of a reset-over-
      enable flop (``$sdffe`` / ``$_SDFFE_*``). An ``$sdffce`` /
      ``$_SDFFCE_*`` resets only while enabled, so its ``SRST`` is gated.
    - With a mux on ``D`` as the gate: the ``SRST`` pin (if any; a mux on
      ``D`` gates nothing on a pin) and the selects of the reset muxes in
      front of the gating mux that :func:`_own_srst_data_leg` looks
      through (``if (rst) q <= 0; else if (en) q <= d;`` after ``proc``,
      the ``$sdffe`` once folded).
    """
    dst_clock = crossing.dst_clock
    dst_flop = crossing.dst_flop
    dst_cell = dst_flop.cell
    rst = flop_reset(dst_cell)
    srst_bits = rst.bits if rst is not None and rst.role == "srst" else ()

    def _local(fanin: set[str]) -> bool:
        return bool(fanin) and all(domains.get(n) == dst_clock for n in fanin)

    # Shape 1: $dffe-style EN gating. Cheap to test (one cell-type
    # lookup plus one pin walk); try first so EN-gated designs skip
    # the more expensive driver-cell aggregation below.
    en_pin = flop_enable_pin(dst_cell) if is_ff_cell(dst_cell.type) else None
    if en_pin is not None:
        en_bits = dst_cell.connections.get(en_pin, ())
        en_int_bits = tuple(b for b in en_bits if isinstance(b, int))
        if en_int_bits:
            en_fanin_flops = _backward_flop_fanin(module, en_int_bits, drivers)
            if _local(en_fanin_flops):
                gate = parse_gate_storage_cell(dst_cell.type)
                reset_gated = dst_cell.type == "$sdffce" or (
                    gate is not None and gate.reset_gated_by_enable
                )
                return en_fanin_flops, () if reset_gated else srst_bits

    if require_hold:
        if reader_counts is None:
            reader_counts = _bit_reader_count(module)
        fanin = _hold_mux_select_fanin(
            module, dst_flop, dst_clock, domains, drivers, reader_counts, _local
        )
        if fanin is None:
            return None
        return fanin, srst_bits + _own_srst_selects(
            module, dst_flop, dst_clock, drivers, reader_counts
        )

    # Shape 2: mux-on-D, optionally through a short chain of
    # transparent buffers. All D bits must trace back to the same
    # origin cell — a bus split across multiple drivers can't be a
    # single gating mux.
    #
    # The flop's own synchronous reset is not a gate (rtl-buddy-cdc#376):
    # between resets the flop samples on every edge, and ``opt_dff``
    # folds the same mux into an ``$sdff`` with no gate left. Test
    # what the reset mux's data leg is driven by instead.
    d_bits: tuple[Bit, ...] = tuple(dst_flop.d)
    ungated: tuple[Bit, ...] = srst_bits
    first = drivers.get(d_bits[0]) if d_bits and isinstance(d_bits[0], int) else None
    if first is not None and module.cells[first[0]].type in MUX2_TYPES:
        if reader_counts is None:
            reader_counts = _bit_reader_count(module)
        leg = _own_srst_data_leg(
            module, dst_flop, dst_clock, domains, drivers, reader_counts
        )
        if leg is not None:
            d_bits = leg
            ungated += _own_srst_selects(
                module, dst_flop, dst_clock, drivers, reader_counts
            )
    driver_cells: set[str] = set()
    for d_bit in d_bits:
        if not isinstance(d_bit, int):
            continue
        drv = _trace_through_bus_buffers(module, d_bit, drivers)
        if drv is None:
            return None
        driver_cells.add(drv[0])
    if len(driver_cells) != 1:
        return None
    drv_cell = module.cells[next(iter(driver_cells))]
    if drv_cell.type not in MUX2_TYPES:
        return None
    s_bits = drv_cell.connections.get("S", ())
    if not s_bits:
        return None
    # Every flop reached in the select-fanin must be in the dst clock
    # domain. A single src-domain flop in there means the "gate" is
    # itself a cross-domain signal — not a valid handshake.
    s_fanin_flops = _backward_flop_fanin(module, s_bits, drivers)
    return (s_fanin_flops, ungated) if _local(s_fanin_flops) else None


def _own_srst_selects(
    module: Module,
    flop: Flop,
    clock: str | None,
    drivers: dict[Bit, tuple[str, str, int]],
    reader_counts: dict[Bit, int],
) -> tuple[Bit, ...]:
    """The selects of the reset muxes :func:`_own_srst_data_leg` looks
    through on ``flop``'s ``D`` (``()`` when it looks through none)."""
    if clock is None:
        return ()
    lanes = _sync_reset_lanes(flop, module, drivers, reader_counts)
    resets = {r for _, r in lanes}
    if len(resets) != 1 or frozenset() in resets:
        return ()
    return tuple(sorted({sel for sel, _ in next(iter(resets))}, key=str))


def _hold_mux_select_fanin(
    module: Module,
    dst_flop: Flop,
    dst_clock: str,
    domains: dict[str, str | None],
    drivers: dict[Bit, tuple[str, str, int]],
    reader_counts: dict[Bit, int] | None,
    local: Callable[[set[str]], bool],
) -> set[str] | None:
    """Mux-form half of :func:`_gated_capture_fanin` with
    ``require_hold``: the select fanin of a hold mux (one leg is
    ``dst_flop``'s own ``Q``) driving ``D`` directly, or behind the
    flop's own local synchronous-reset mux; ``None`` otherwise."""
    if reader_counts is None:
        reader_counts = _bit_reader_count(module)
    d_bits: tuple[Bit, ...] = _own_srst_data_leg(
        module, dst_flop, dst_clock, domains, drivers, reader_counts
    ) or tuple(dst_flop.d)
    q_bits = tuple(dst_flop.q)
    if not d_bits or len(d_bits) != len(q_bits):
        return None
    mux: Cell | None = None
    hold_pin: str | None = None
    for i, d_bit in enumerate(d_bits):
        drv = drivers.get(d_bit) if isinstance(d_bit, int) else None
        if drv is None or drv[1] != "Y":
            return None
        cell = module.cells[drv[0]]
        if cell.type not in MUX2_TYPES or (mux is not None and cell is not mux):
            return None
        mux = cell
        idx = drv[2]
        pins = [
            p
            for p in ("A", "B")
            if idx < len(cell.connections.get(p, ()))
            and cell.connections[p][idx] == q_bits[i]
        ]
        if len(pins) != 1 or (hold_pin is not None and pins[0] != hold_pin):
            return None
        hold_pin = pins[0]
    if mux is None:
        return None
    s_bits = mux.connections.get("S", ())
    s_fanin_flops = _backward_flop_fanin(module, s_bits, drivers)
    return s_fanin_flops if local(s_fanin_flops) else None


def _is_gray_xor_pair(plain: Sequence[Bit], shifted: Sequence[Bit]) -> bool:
    """``shifted`` is ``plain >> 1``: ``shifted[i] == plain[i+1]`` for every
    ``i < N-1`` and ``shifted[N-1]`` is the constant the logical shift fills
    in. The two operands of a gray encoder's ``$xor``, in either order — the
    caller tries both because XOR is commutative (rtl-buddy-cdc#365).
    """
    n = len(plain)
    return (
        n >= 2
        and len(shifted) == n
        and all(
            isinstance(plain[i + 1], int)
            and isinstance(shifted[i], int)
            and plain[i + 1] == shifted[i]
            for i in range(n - 1)
        )
        and isinstance(shifted[n - 1], str)
    )


def _is_gray_encoded_source(
    module: Module,
    src_flop: Flop,
    drivers: dict[Bit, tuple[str, str, int]],
    max_back_hops: int = 8,
) -> bool:
    """Detect the canonical gray-encoding pattern in the source flop's
    fanin.

    A gray counter computes ``g = b ^ (b >> 1)`` where ``b`` is the
    binary value. ``b >> 1`` is a logical right-shift of one
    position, so the shifted operand's bit ``i`` is the unshifted
    operand's bit ``i+1``. After Yosys flattening the right-shift
    becomes pure wire-routing — the ``$xor`` cell sees::

        A = (b[0], b[1], ..., b[N-1])
        B = (b[1], b[2], ..., b[N-1], '0')   # MSB padded with constant

    We walk the source flop's D fanin backward through combinational
    cells (bounded by ``max_back_hops``) looking for any ``$xor``
    whose A/B pair satisfies ``A[i+1] == B[i]`` for ``i < N-1`` and
    ``B[N-1]`` is a constant — or the same with A and B swapped, since
    ``(b >> 1) ^ b`` is the same encoder (rtl-buddy-cdc#365; see
    :func:`_is_gray_xor_pair`). That signature is essentially unique to
    gray encoding and is what async-FIFO pointers produce.
    """
    seen: set[Bit] = set()
    frontier: list[tuple[Bit, int]] = [(b, 0) for b in src_flop.d if isinstance(b, int)]
    while frontier:
        nxt: list[tuple[Bit, int]] = []
        for bit, depth in frontier:
            if bit in seen or depth > max_back_hops:
                continue
            seen.add(bit)
            drv = drivers.get(bit)
            if drv is None:
                continue
            cell_name, port_name, _idx = drv
            if port_name == "Q":
                # Reached a flop — that's another register's output.
                # Don't traverse into a different domain's logic.
                continue
            cell = module.cells[cell_name]
            if cell.type == "$xor":
                a_bits = cell.connections.get("A", ())
                b_bits = cell.connections.get("B", ())
                # XOR is commutative: ``(b >> 1) ^ b`` puts the shifted
                # operand on A (rtl-buddy-cdc#365).
                if _is_gray_xor_pair(a_bits, b_bits) or _is_gray_xor_pair(
                    b_bits, a_bits
                ):
                    return True
            for in_port, in_bits in cell.connections.items():
                if in_port in _OUTPUT_PINS:
                    continue
                for b in in_bits:
                    if isinstance(b, int):
                        nxt.append((b, depth + 1))
        frontier = nxt
    if REGROUPED_ATTR in src_flop.cell.attributes:
        return _is_functional_gray_source(module, src_flop, drivers)
    return False


def _is_functional_gray_source(
    module: Module,
    src_flop: Flop,
    drivers: dict[Bit, tuple[str, str, int]],
    max_candidates: int = 8,
) -> bool:
    """Gate-level fallback of :func:`_is_gray_encoded_source`
    (rtl-buddy-cdc#337): ``src_flop``'s ``D`` *computes* the gray code
    of another register's ``D`` or ``Q`` vector ``v`` —
    ``D[i] == v[i] ^ v[i+1]`` and ``D[N-1] == v[N-1]`` as functions —
    whatever gates synthesis built it from.

    ``abc`` re-derives ``bin_next ^ (bin_next >> 1)`` straight from the
    binary register (``g[0] = ~b[1]`` for an incrementer), so the
    ``$xor`` the structural detector keys on is gone while the function
    is not. ``v`` is looked for only among the registers whose ``Q``
    feeds ``D``'s cone, and the cone must be small enough for
    :func:`gate_eval.cone_tables`; anything else is "not gray". Only
    consulted for a register :mod:`rtl_buddy_cdc.regroup` rebuilt from
    gate-level flops, so an RTL-level netlist's verdict never depends on
    it.
    """
    d = tuple(src_flop.d)
    n = len(d)
    if n < 2 or not all(isinstance(b, int) for b in d):
        return False
    cone = cone_tables(module, [d], drivers)
    if cone is None:
        return False
    # Registers whose Q is a leaf of D's cone (the leaves are exactly the
    # cone bits with no comb driver).
    regs: list[str] = []
    stack: list[Bit] = list(d)
    seen: set[Bit] = set()
    while stack and len(regs) < max_candidates:
        bit = stack.pop()
        if not isinstance(bit, int) or bit in seen:
            continue
        seen.add(bit)
        drv = drivers.get(bit)
        if drv is None:
            continue
        cell = module.cells[drv[0]]
        if drv[1] == "Q":
            if cell.name != src_flop.cell.name and cell.name not in regs:
                regs.append(cell.name)
            continue
        if drv[1] != "Y":
            continue  # a blackbox output: a leaf, like a port
        for pin, bits in cell.connections.items():
            if pin not in _OUTPUT_PINS:
                stack.extend(bits)
    for name in regs:
        cell = module.cells[name]
        for pin in ("D", "Q"):
            v = tuple(cell.connections.get(pin, ()))
            if len(v) != n:
                continue
            tables = cone_tables(module, [d, v], drivers)
            if tables is None:
                continue
            dt, vt = tables
            if dt[n - 1] == vt[n - 1] and all(
                dt[i] == vt[i] ^ vt[i + 1] for i in range(n - 1)
            ):
                return True
    return False


def _index_flops_by_d(
    flops: Iterable[Flop],
) -> dict[tuple[Bit, ...], tuple[Flop, ...]]:
    """Group ``flops`` by their full ``D`` bit tuple."""
    by_d: dict[tuple[Bit, ...], list[Flop]] = {}
    for f in flops:
        by_d.setdefault(tuple(f.d), []).append(f)
    return {d: tuple(fs) for d, fs in by_d.items()}


def _is_multibit_sync_first_stage(
    module: Module,
    dst_flop: Flop,
    dst_clock: str,
    domains: dict[str, str | None],
    flops_by_d: dict[tuple[Bit, ...], tuple[Flop, ...]] | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> bool:
    """Test whether ``dst_flop`` is the first stage of a multi-bit
    synchronizer chain.

    Canonical shape: a width-N flop whose ``Q`` drives the ``D`` of
    another width-N flop in the same clock domain, lane-for-lane (so
    ``Q[i] == nextflop.D[i]`` for every ``i``). This is exactly what
    ``ip_cdc_sync`` produces for ``WIDTH > 1`` after Yosys flatten —
    one multi-bit cell per stage, lane-aligned. Async-FIFO pointer
    crossings use this exact pattern with gray-coded data, which is
    safe because at most one bit changes per source cycle.

    Lane-wise alignment is what makes this *gray-friendly*: a generic
    multi-bit sync chain doesn't promise gray-coding in the source,
    but in practice the only well-known reason to wire one up is for
    a gray-coded crossing. We therefore accept it as the gray-code
    structural case; users who want stricter behaviour can keep
    asserting via ``set_clock_groups`` and the rule pass.

    A **synchronous reset** on the second stage puts a ``$mux`` between
    the stages after ``proc`` (``if (rst) s2 <= '0; else s2 <= s1;``),
    so ``Q`` is that mux's data leg rather than the next flop's ``D``
    (rtl-buddy-cdc#366). The muxes are looked through when they are what
    the single-bit chain walk already steps over
    (:func:`_constant_leg_reset_mux_data_bits`, here with ``whole``: the
    reset muxes ``opt_dff`` folds, chained ones included, on every lane by
    the same selects, so the folded stage is one cell; rtl-buddy-cdc#390),
    whatever drives their selects: after ``opt_dff``
    the reset is folded into an ``$sdff`` whose ``D`` is ``Q`` directly,
    which the plain lane test accepts, and a reset from another domain is
    a crossing of its own, reported on its own (rtl-buddy-cdc#383).

    ``flops_by_d`` is the rule context's :attr:`_RuleContext.flops_by_d`
    index. Rule callers must pass it, and ``ctx`` for the reset-mux
    look-through's driver / reader / consumer maps: without them this
    rescans every cell of ``module``, which is O(cells) per crossing.
    """
    if len(dst_flop.q) < 2:
        return False
    width = len(dst_flop.q)
    if len(dst_flop.d) != width:
        return False
    q_bits = tuple(dst_flop.q)
    if not all(isinstance(b, int) for b in q_bits):
        return False
    if flops_by_d is None:
        flops_by_d = _index_flops_by_d(find_flops(module))
    for f in flops_by_d.get(q_bits, ()):
        if f.cell.name == dst_flop.cell.name:
            continue
        if domains.get(f.cell.name) == dst_clock:
            return True
    nxt = _srst_mux_next_stage(module, q_bits, flops_by_d, ctx)
    return (
        nxt is not None
        and nxt.cell.name != dst_flop.cell.name
        and domains.get(nxt.cell.name) == dst_clock
    )


def _srst_mux_next_stage(
    module: Module,
    q_bits: tuple[Bit, ...],
    flops_by_d: dict[tuple[Bit, ...], tuple[Flop, ...]],
    ctx: _RuleContext | None,
) -> Flop | None:
    """The flop behind the synchronous-reset muxes whose data leg is
    exactly ``q_bits`` (rtl-buddy-cdc#366), or ``None``.

    Candidates are found from ``q_bits``' consumers, forward through
    muxes that take the whole vector on a data leg (a chain of reset muxes,
    rtl-buddy-cdc#390); the shape test is
    :func:`_constant_leg_reset_mux_data_bits` with ``whole`` (every lane
    reset by the same selects, so ``opt_dff`` keeps the next stage one
    cell), shared with the single-bit chain walk (#301 / #304). A mux it
    rejects (an enable mux, a live other leg, a ``$pmux``, a mux output
    read elsewhere) is not looked through here either.
    """
    if ctx is not None:
        bit_drivers = ctx.bit_drivers
        reader_counts = ctx.reader_counts
        bit_consumers = ctx.bit_consumers
    else:
        bit_drivers = _bit_drivers(module)
        reader_counts = _bit_reader_count(module)
        consumer_map: dict[Bit, list[tuple[str, str, int]]] = defaultdict(list)
        for c in module.cells.values():
            for pin in ("A", "B"):
                for i, b in enumerate(c.connections.get(pin, ())):
                    consumer_map[b].append((c.name, pin, i))
        bit_consumers = {b: tuple(v) for b, v in consumer_map.items()}
    seen: set[str] = set()
    frontier = [q_bits]
    for _ in range(_MAX_RESET_MUXES):
        nxt_frontier: list[tuple[Bit, ...]] = []
        for vec in frontier:
            for cell_name, pin, _idx in bit_consumers.get(vec[0], ()):
                cell = module.cells.get(cell_name)
                if (
                    cell is None
                    or cell_name in seen
                    or cell.type not in MUX2_TYPES
                    or pin not in ("A", "B")
                    or tuple(cell.connections.get(pin, ())) != vec
                ):
                    continue
                seen.add(cell_name)
                y = tuple(cell.connections.get("Y", ()))
                for f in flops_by_d.get(y, ()):
                    leg = _constant_leg_reset_mux_data_bits(
                        f, module, bit_drivers, reader_counts, whole=True
                    )
                    if leg == q_bits:
                        return f
                nxt_frontier.append(y)
        if not nxt_frontier:
            break
        frontier = nxt_frontier
    return None


def _own_srst_data_leg(
    module: Module,
    flop: Flop,
    clock: str | None,
    domains: dict[str, str | None],
    bit_drivers: dict[Bit, tuple[str, str, int]],
    reader_counts: dict[Bit, int],
) -> tuple[Bit, ...] | None:
    """The data leg behind ``flop``'s own synchronous reset, or ``None``
    when ``flop``'s ``D`` is not one (rtl-buddy-cdc#376, #383).

    ``if (rst) q <= '0; else q <= x;`` lowers, after ``proc``, to a
    constant-leg ``$mux`` in front of ``D``; ``opt_dff`` (and the slang
    frontend) fold the same source into an ``$sdff`` whose ``D`` is ``x``
    directly. A reset is part of the flop, so every structural test that
    asks "what does this flop sample" looks through it and reads ``x``,
    which keeps the two netlist forms on the same verdict.

    The muxes qualify when they are the shape
    :func:`_constant_leg_reset_mux_data_bits` accepts with ``whole`` (the
    reset muxes ``opt_dff`` folds, on every lane, by the same selects, so
    the folded flop stays one cell; rtl-buddy-cdc#390), whatever drives
    their selects. ``opt_dff`` folds it into ``SRST`` on that
    shape alone, so a select from another domain is looked through too
    (rtl-buddy-cdc#383): the crossing it carries is found through the
    select (or the ``SRST`` pin) and reported on its own, CDC-001 /
    RDC-003 …, in both forms. Requiring a local select made the two forms
    disagree — a gated bus behind a foreign sync reset was CDC-004 in the
    ``proc`` form and a gated (CDC-012) capture in the ``$sdffe`` form.

    ``clock`` and ``domains`` are kept for the callers' convenience; a
    flop with no traceable clock (``clock is None``) is not looked
    through.
    """
    if clock is None:
        return None
    return _constant_leg_reset_mux_data_bits(
        flop, module, bit_drivers, reader_counts, whole=True
    )


def check_cdc_004(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-004 — Multi-bit bus crossing without gating or gray-coding.

    A multi-bit data path that crosses clock domains needs an extra
    coherence mechanism on top of per-bit synchronization, because
    individual bits can settle on different destination cycles.
    Three patterns are accepted:

    - **Handshake / load-enable gating** — destination flops only
      sample the bus when a synchronized control signal allows it
      (the golden ``ip_cdc_handshake`` shape).
    - **Gray-coded crossing into a multi-bit sync chain** — the
      destination is itself a multi-bit synchronizer (e.g. async-FIFO
      pointer sync), so each lane is independently filtered for
      metastability. This is correct iff the source actually toggles
      one bit at a time; gray-coded counters guarantee that.
    - **User-asserted gray-coding** — the source wire is annotated
      ``(* cdc_gray *)`` (or ``(* gray_code *)``), telling the
      analyzer to trust the gray-counter promise even when the
      structural detector can't see the sync chain.

    Port-sourced bus crossings (``src_flop is None``) can be cleared
    only by the gating pattern. Both gray-coding paths key off a
    source register — the structural detector pattern-matches the
    canonical ``g = b ^ (b >> 1)`` shape in the source flop's fanin,
    and the user-assertion path consults the source flop's attribute
    set — so neither has a port-side equivalent. Typed top-level
    buses crossing an async boundary must either be gated by a
    synchronized load enable or be waived.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []
    orphan_lanes: list[Crossing] = []

    for c in crossings:
        if c.width <= 1:
            if c.src_flop is not None and ORPHAN_ATTR in c.src_flop.cell.attributes:
                orphan_lanes.append(c)
            continue
        if c.src_flop is not None and c.src_flop.cell.name in ctx.user_grays:
            # Explicit user assertion of gray-coding.
            continue
        # The register behind an abstracted block's output pin, as the
        # greybox body describes it (rtl-buddy-cdc#405): the same three
        # acceptances a source flop gets below.
        reg = None
        if c.src_flop is None:
            bsrc = _boundary_source_of(c, ctx)
            reg = bsrc.driver if bsrc is not None else None
        if reg is not None and reg.marks & {"gray", "static"}:
            continue
        if (
            reg is not None
            and reg.gray
            and _is_multibit_sync_first_stage(
                module, c.dst_flop, c.dst_clock, ctx.domains, ctx.flops_by_d, ctx=ctx
            )
        ):
            continue
        if c.src_flop is not None and c.src_flop.cell.name in ctx.user_statics:
            # Explicit user assertion of quasi-static source: the bus
            # is held constant during the operating window, so dst-side
            # sampling is coherent regardless of width.
            continue
        if (
            c.src_flop is not None
            and _is_multibit_sync_first_stage(
                module, c.dst_flop, c.dst_clock, ctx.domains, ctx.flops_by_d, ctx=ctx
            )
            and _is_gray_encoded_source(module, c.src_flop, ctx.bit_drivers)
        ):
            # Structural gray-coded crossing: source has the canonical
            # gray-encode XOR pattern AND the destination is a
            # multi-bit synchronizer chain. This is the async-FIFO
            # pointer shape and is correct by construction.
            continue
        if _is_gated_bus_crossing(
            module, c, ctx.domains, ctx.bit_drivers, ctx.reader_counts
        ) or _gated_into_boundary(c, ctx):
            continue
        violations.append(
            Violation(
                rule_id="CDC-004",
                severity="error",
                message=(
                    f"unprotected bus crossing on {c.src_clock} → "
                    f"{c.dst_clock}: {c.width}-bit path with no "
                    f"recognized gating or gray-coding "
                    f"(src: {c.src_name}, "
                    f"dst flop: {c.dst_flop.name})"
                ),
                crossing=c,
                cell_name=c.dst_flop.cell.name,
            )
        )
    violations.extend(_orphan_bus_violations(module, orphan_lanes, ctx))
    return violations


def _orphan_bus_violations(
    module: Module, lanes: list[Crossing], ctx: _RuleContext
) -> list[Violation]:
    """CDC-004's conservative fallback for gate-level flops that
    :mod:`rtl_buddy_cdc.regroup` could not rebuild into a register
    (tagged :data:`~rtl_buddy_cdc.regroup.ORPHAN_ATTR`: no surviving
    netname, or bits synthesis merged; rtl-buddy-cdc#337).

    Without the register, a bus whose bits each pass a 2FF synchroniser
    is W clean one-bit crossings — the CDC-004 bug, silenced. Orphans
    assigned in the same ``always`` block (the cell's ``src``) that
    cross between the same two domains are reported as one possible
    bus instead, unless every lane is load-gated in the destination
    domain (:func:`_is_gated_bus_crossing`). Gray coding cannot be
    recognised without the register, so it is not an exemption.
    ``warning``, not ``error``: the grouping is a guess — two scalar
    registers of one block whose names were both lost look the same.
    """
    groups: dict[tuple[str, str, str], dict[str, Crossing]] = {}
    for c in lanes:
        assert c.src_flop is not None
        src = c.src_flop.cell.attributes.get("src")
        if not src:
            continue
        key = (src, c.src_clock, c.dst_clock)
        groups.setdefault(key, {}).setdefault(c.src_flop.cell.name, c)
    out: list[Violation] = []
    for (_src, src_clock, dst_clock), by_src in sorted(groups.items()):
        if len(by_src) < 2:
            continue
        group = [by_src[name] for name in sorted(by_src)]
        if all(
            _is_gated_bus_crossing(
                module, c, ctx.domains, ctx.bit_drivers, ctx.reader_counts
            )
            for c in group
        ):
            continue
        first = group[0]
        out.append(
            Violation(
                rule_id="CDC-004",
                severity="warning",
                message=(
                    f"possible unprotected bus crossing on {src_clock} → "
                    f"{dst_clock}: {len(group)} one-bit gate-level flops "
                    f"assigned in one block cross independently, and their "
                    f"register could not be rebuilt from the netlist's names, "
                    f"so gating or gray-coding cannot be checked "
                    f"(src: {', '.join(sorted(by_src)[:4])}"
                    f"{', …' if len(group) > 4 else ''})"
                ),
                crossing=first,
                cell_name=first.dst_flop.cell.name,
            )
        )
    return out


def check_cdc_005(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-005 — Reconvergent synchronizers.

    Fires when a single source-domain flop fans out to two or more
    *independent* synchronizer chains in the same destination domain
    AND the synchronized outputs reconverge downstream. Each chain
    individually filters metastability, but their resolution times
    can differ by a destination cycle, so any downstream logic that
    recombines the synchronized outputs may observe a value pair
    that was never simultaneously true at the source.

    Phase 2 (issue #33) filters out groups whose forward cones don't
    intersect — having redundant synchronizers without a
    recombination point isn't itself a bug, just a code smell, and
    pure-structural reporting on it was the rule's biggest
    false-positive source.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []

    # Group single-bit, properly synchronized crossings by source flop
    # + destination domain. We require depth>=2 so we don't double-fire
    # against CDC-001 (the depth==1 cases will be reported there).
    grouped: dict[tuple[str, str], list[Crossing]] = defaultdict(list)
    # Source name -> the cell to anchor on, for a single-bit output pin of
    # an abstracted block: the register behind it is a flop in a flat run
    # (rtl-buddy-cdc#405).
    boundary_srcs: dict[str, str] = {}
    for c in crossings:
        if c.width != 1:
            continue
        if c.src_flop is not None:
            src_name = c.src_flop.cell.name
        elif c.src_boundary is not None:
            src_name = ".".join(c.src_boundary)
            src = ctx.boundary_source_by_label.get(src_name)
            if src is None or src.width != 1:
                continue
            boundary_srcs[src_name] = c.src_boundary[0]
        else:
            # Reconvergence is defined by a single source flop fanning
            # out to multiple sync chains; port sources don't have the
            # metastability-resolution behaviour the rule is testing.
            continue
        depth = _effective_sync_chain_depth(module, c.dst_flop, c.dst_clock, ctx)
        if depth < 2:
            continue
        grouped[(src_name, c.dst_clock)].append(c)

    for (src_name, dst_clk), group in grouped.items():
        if len(group) < 2:
            continue
        # Reconvergence filter (issue #33): walk forward from each
        # chain's *terminal* flop's Q and look for any downstream cell
        # reached by ≥2 chains. The walk uses
        # :func:`_forward_reachable_cells` so a recombination point
        # that isn't itself a flop (e.g. a comb reduction driving an
        # unregistered top-level port) still counts. Chain-internal
        # flops are excluded so chains never "reconverge on
        # themselves" — only genuinely downstream cells count. If no
        # downstream cell is reached by 2+ chains, the group's
        # redundancy is harmless and we don't fire.
        appears_in: dict[str, int] = defaultdict(int)
        for c in group:
            chain = _sync_chain_flops(
                module,
                c.dst_flop,
                c.dst_clock,
                ctx.domains,
                ctx.reader_counts,
                ctx.d_bit_to_single_bit_flop,
                ctx.srst_mux_data_bit_to_single_bit_flop,
            )
            terminal = chain[-1]
            chain_internal = {f.cell.name for f in chain}
            reached = _forward_reachable_cells(
                module,
                start_bits=terminal.q,
                consumers=ctx.bit_consumers,
            )
            for cell_name in reached - chain_internal:
                appears_in[cell_name] += 1
        boundary = _boundary_reconvergence(group, ctx)
        if boundary is None and not any(count >= 2 for count in appears_in.values()):
            continue

        dst_names = sorted(c.dst_flop.cell.name for c in group)
        where = ""
        if boundary is not None:
            inst, ports = boundary
            where = (
                f" — the recombination is INSIDE abstracted boundary "
                f"`{inst}` (ports {', '.join(ports)}), lifted from its "
                f"per-module analysis"
            )
        violations.append(
            Violation(
                rule_id="CDC-005",
                severity="warning",
                message=(
                    f"reconvergent synchronizers: source "
                    f"{_source_desc(src_name, src_name in boundary_srcs)} "
                    f"drives {len(group)} independent sync "
                    f"chains in domain {dst_clk} (dst flops: "
                    f"{', '.join(dst_names)}); independent metastability "
                    f"resolution can produce mismatched synchronized "
                    f"values when these outputs recombine{where}"
                ),
                crossing=group[0],
                cell_name=boundary_srcs.get(src_name, src_name),
            )
        )
    return violations


def _boundary_reconvergence(
    group: list[Crossing],
    ctx: _RuleContext,
) -> tuple[str, tuple[str, ...]] | None:
    """Reconvergence *inside* an abstracted boundary, lifted (#261).

    CDC-005's structural filter walks forward from each chain terminal to
    find a cell that observes both synchronised values. At a boundary the
    walk dead-ends: the virtual sink standing in for the block's input
    pin has an empty ``Q`` and the subtree's internal graph is severed by
    the star-collapse. That blind spot is precisely why #259 had to
    *decline* a single-clock block with ≥2 incoming crossings.

    The compositional pass fills it in: it records, per module, the input
    ports whose captured values recombine internally, and
    ``compose_boundaries`` publishes them per instance in
    ``ctx.boundary_reconvergence``. Here we ask whether ≥2 crossings of
    this group (already established as coming from one source flop into
    one destination domain, each behind a ≥2-deep chain) enter two ports
    of one recorded group. That is the same predicate the flat rule
    applies, evaluated on the fact the boundary hid.

    Returns ``(instance, ports)`` for the report, or ``None``.
    """
    if not ctx.boundary_reconvergence:
        return None
    by_instance: dict[str, set[str]] = defaultdict(set)
    for c in group:
        if c.dst_boundary is not None:
            by_instance[c.dst_boundary[0]].add(c.dst_boundary[1])
    for inst in sorted(by_instance):
        entered = by_instance[inst]
        if len(entered) < 2:
            continue
        for recorded in ctx.boundary_reconvergence.get(inst, frozenset()):
            hit = entered & set(recorded)
            if len(hit) >= 2:
                return inst, tuple(sorted(hit))
    return None


# Single-input cells that pass one bit through (inverted or not). A
# chain of them from one port to a synchroniser's ``D`` is a wire for
# CDC-006: a function of one input cannot glitch on its own
# (rtl-buddy-cdc#360). ``$logic_not`` / ``$reduce_bool`` reduce their
# whole ``A`` operand and count only on a one-bit operand.
_CDC_006_WIRE_TYPES: frozenset[str] = frozenset(
    {"$buf", "$pos", "$not", "$_BUF_", "$_NOT_", "$logic_not", "$reduce_bool"}
)
_REDUCING_WIRE_TYPES: frozenset[str] = frozenset({"$logic_not", "$reduce_bool"})


def _comb_driven_bits(
    module: Module,
    bits: Iterable[Bit],
    drivers: dict[Bit, tuple[str, str, int]],
) -> tuple[Bit, ...]:
    """The bits among ``bits`` that a combinational cell drives, looking
    through single-input buffers / inverters.

    Each bit is followed back while its driver is a one-input
    :data:`_CDC_006_WIRE_TYPES` cell. It ends at a top-level port or a
    constant (no driver: a wire, not returned), a flop / storage output
    (not returned), or a genuine combinational cell — whose output bit
    is returned. Used by CDC-006: only logic between a foreign source and
    a synchroniser can produce the glitch the rule is about.
    """
    out: list[Bit] = []
    for b in bits:
        seen: set[Bit] = set()
        while isinstance(b, int) and b not in seen:
            seen.add(b)
            drv = drivers.get(b)
            if drv is None:
                break
            cell_name, out_port, idx = drv
            cell = module.cells[cell_name]
            if is_ff_cell(cell.type) or is_latch_cell(cell.type) or out_port == "Q":
                break
            a = cell.connections.get("A", ())
            y = cell.connections.get("Y", ())
            if cell.type in _CDC_006_WIRE_TYPES and set(cell.connections) == {"A", "Y"}:
                if len(a) == 1:
                    b = a[0]
                    continue
                if len(a) == len(y) and cell.type not in _REDUCING_WIRE_TYPES:
                    b = a[idx]  # bitwise: lane idx of Y is lane idx of A
                    continue
            out.append(b)
            break
    return tuple(out)


def check_cdc_006(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-006 — Glitchy combinational source on a control crossing.

    Fires when a synchronizer first stage's ``D`` pin traces back —
    through combinational logic only — to one or more top-level input
    ports without an intervening source-domain flop. The synchronizer
    can therefore sample a transient comb-output value that never
    represented a stable input state.

    A "synchronizer first stage" here is a flop with chain depth >= 2
    in its own clock domain (so CDC-001 doesn't already cover the
    case). Top-level ports declared as clocks in the SDC are
    intentionally ignored — they aren't logic data, just a clock
    signal whose level is irrelevant to data correctness.

    There must be an actual combinational cell between the port and the
    first stage (rtl-buddy-cdc#360). A port wired straight to ``D`` —
    or through single-input buffers / inverters, or through the stage's
    own constant-leg synchronous-reset ``$mux`` (part of the flop, #304)
    — is an ordinary port-sourced crossing: the 2FF chain handles it,
    and a missing chain is CDC-001's.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []

    clock_ports: set[str] = set()
    typing: PortTyping | None = None
    if clock_spec is not None:
        for clk in clock_spec.clocks.values():
            clock_ports.update(clk.ports)
        typing = _port_typing(ctx, module, clock_spec)

    # Synchroniser first stages: the design's flops, and the input pins of
    # abstracted blocks whose first internal stage was proven to head a
    # chain (rtl-buddy-cdc#405) — in a flat run that stage is a flop here.
    stages: list[tuple[str, Flop | None, tuple[Bit, ...]]] = [
        (f.cell.name, f, f.d) for f in ctx.flops
    ]
    stages.extend(
        (sink, None, (bit,))
        for bit, sink in sorted(ctx.boundary_sink_by_bit.items(), key=lambda kv: kv[1])
    )
    sink_hits: dict[str, tuple[str, str, list[tuple[str, str | None]]]] = {}
    for cell_name, f, stage_d in stages:
        my_clk = (
            ctx.domains.get(cell_name)
            if f is not None
            else ctx.boundary_sink_clocks.get(cell_name)
        )
        if my_clk is None:
            continue
        # User-marked synchronizers are explicitly trusted regardless
        # of the input shape.
        if cell_name in ctx.user_syncs:
            continue
        # We only fire on flops that are bona fide synchronizer first
        # stages — i.e. the chain on the destination side is >= 2.
        if f is not None:
            depth = _effective_sync_chain_depth(module, f, my_clk, ctx)
        else:
            depth = ctx.boundary_sync_depth[cell_name]
        if depth < 2:
            continue
        fanin_flops, _ = _backward_fanin(module, stage_d, ctx.bit_drivers)
        # If a real source-domain flop exists in the fanin, this
        # crossing is already covered by CDC-001/-002/-003 logic.
        if fanin_flops:
            continue
        # Only ports that reach D through a real combinational cell can
        # glitch it (#360). Step over the stage's own sync-reset mux
        # first: the reset only forces a constant.
        d_bits = (
            _own_srst_data_leg(
                module, f, my_clk, ctx.domains, ctx.bit_drivers, ctx.reader_counts
            )
            if f is not None
            else None
        ) or stage_d
        comb_bits = _comb_driven_bits(module, d_bits, ctx.bit_drivers)
        if f is None and ctx.boundary_sink_comb_hops.get(cell_name):
            # The comb cell is inside the block, between its pin and the
            # first stage (rtl-buddy-cdc#405).
            comb_bits = tuple(dict.fromkeys((*comb_bits, *d_bits)))
        if not comb_bits:
            continue
        reached_bits: set[Bit] = set()
        _, fanin_ports = _backward_fanin(
            module, comb_bits, ctx.bit_drivers, port_bits=reached_bits
        )
        # Drop ports that are top-level clocks (clock leakage into
        # data paths is a CDC-008 shape, not CDC-006) and ports that
        # the SDC has explicitly typed into the *same* domain as the
        # destination flop via `set_input_delay -clock <my_clk>`.
        # ``my_clk`` is a ``ctx.domains`` value: already the canonical
        # clock name (rtl-buddy-cdc#358), not a port to rename.
        my_clock_name: str | None = my_clk if clock_spec is not None else None
        flagged_ports: list[tuple[str, str | None]] = []
        for p in sorted(fanin_ports):
            if p in clock_ports:
                continue
            # A port typed bit by bit (rtl-buddy-cdc#394) is judged on the
            # bits that reach this stage, one clock group at a time.
            groups: list[tuple[str | None, tuple[int, ...] | None]] = [(None, None)]
            if typing is not None:
                groups = _reached_port_groups(typing, module.ports[p], reached_bits)
            for port_clk, positions in groups:
                # Unconstrained ports belong to CDC-011, not CDC-006. The
                # right fix for them is SDC typing, not "register the
                # source"; firing CDC-006 here would push the wrong
                # remediation.
                if port_clk == UNCONSTRAINED_SENTINEL:
                    continue
                if (
                    port_clk is not None
                    and my_clock_name is not None
                    and clock_spec is not None
                ):
                    # Both ends typed: only fire when the port's clock
                    # resolves to a different root than the sync's clock.
                    # If they match, the user has asserted same-domain
                    # timing — no CDC issue.
                    if clock_spec.resolve(port_clk) == clock_spec.resolve(
                        my_clock_name
                    ):
                        continue
                label = p if typing is None else typing.label(p, positions)
                flagged_ports.append((label, port_clk))
        if not flagged_ports:
            continue
        if f is None:
            # Several pins of one block can feed one first stage inside
            # it (a gate over two inputs): one finding for that stage,
            # as the flat run gives.
            stage = ctx.boundary_chain_stages.get(cell_name)
            key = stage[0][0] if stage else cell_name
            hit = sink_hits.setdefault(key, (cell_name, my_clk, []))
            hit[2].extend(fp for fp in flagged_ports if fp not in hit[2])
            continue
        violations.append(
            _cdc_006_violation(cell_name, cell_name, my_clk, flagged_ports)
        )
    for key, (sink, my_clk, flagged_ports) in sorted(sink_hits.items()):
        where = (
            f"{key} (abstracted block input {sink})"
            if key != sink
            else (f"abstracted block input {sink}")
        )
        violations.append(_cdc_006_violation(where, sink, my_clk, flagged_ports))
    return violations


def _cdc_006_violation(
    where: str,
    cell_name: str,
    my_clk: str,
    flagged_ports: list[tuple[str, str | None]],
) -> Violation:
    port_descs = ", ".join(
        f"{p}" if pc is None else f"{p} (clock={pc})" for p, pc in flagged_ports
    )
    return Violation(
        rule_id="CDC-006",
        severity="error",
        message=(
            f"glitchy combinational source on synchronizer "
            f"{where} (clk={my_clk}): D pin is driven "
            f"by combinational logic with no registering flop, "
            f"reaching unregistered top-level port(s): "
            f"{port_descs}"
        ),
        cell_name=cell_name,
    )


def _clock_network_cells(
    module: Module,
    drivers: dict[Bit, tuple[str, str, int]],
    *,
    flops: Iterable[Flop] | None = None,
    extra_clock_bits: Iterable[Bit] = (),
) -> set[str]:
    """Cells whose output transitively drives some flop's ``CLK`` pin.

    These cells form the legitimate clock-distribution network
    (buffers, ICGs, clock muxes, dividers, etc.); reading a clock
    signal on one of their input pins is *expected*, not a bug.
    Used by CDC-008 to suppress false positives on intentional clock
    gating / muxing structures.

    ``flops`` is ``find_flops(module)`` when the caller already has it.
    ``extra_clock_bits`` are clock sinks that are not flops' — the clock
    pins of abstracted instances (rtl-buddy-cdc#402), whose flattened
    flops would have seeded the walk.
    """
    cells: set[str] = set()
    seen_bits: set[Bit] = set()
    frontier: list[Bit] = []
    for f in find_flops(module) if flops is None else flops:
        if isinstance(f.clk, int):
            frontier.append(f.clk)
    frontier.extend(b for b in extra_clock_bits if isinstance(b, int))
    while frontier:
        nxt: list[Bit] = []
        for bit in frontier:
            if bit in seen_bits:
                continue
            seen_bits.add(bit)
            drv = drivers.get(bit)
            if drv is None:
                continue
            cell_name, _out_port, _idx = drv
            if cell_name in cells:
                continue
            cells.add(cell_name)
            cell = module.cells[cell_name]
            for _port, in_bits in _clock_walk_inputs(cell):
                for b in in_bits:
                    if isinstance(b, int):
                        nxt.append(b)
        frontier = nxt
    return cells


def _clock_walk_inputs(cell: Cell) -> list[tuple[str, Sequence[Bit]]]:
    """The input pins :func:`_clock_network_cells` walks back through.

    A latch on the clock network is an ICG's enable latch: only its
    enable pin carries the clock, and its data pin leads into the logic
    that computes the gate enable, which is data. Every input of any
    other cell is walked, so a divider flop's toggle path stays on the
    network.
    """
    if is_latch_cell(cell.type):
        return [
            (port, cell.connections[port])
            for port in ("EN", "E")
            if port in cell.connections
        ]
    return [
        (port, bits)
        for port, bits in cell.connections.items()
        if port not in _OUTPUT_PINS
    ]


# Fallback clock-pin name allow-list for CDC-008's per-pin blackbox
# exemption (FIX 4) when the caller did not supply a traced
# ``boundary_clock_pins`` map. Mirrors ``abstract._CLOCK_PIN_NAMES``;
# kept local so the rule pack stays import-light.
_BLACKBOX_CLOCK_PIN_NAMES: frozenset[str] = frozenset(
    {"CLK", "clk", "C", "clock", "clk_i"}
)


def check_cdc_008(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-008 — Clock signal used as data.

    Fires when a bit that drives any flop's ``CLK`` pin (or that's
    declared as a clock in the SDC) is also wired into a non-clock
    pin on a cell that isn't part of the clock-distribution network.

    Clocks ride on dedicated low-skew networks; sampling them as data
    delivers the high-frequency edge toggle, breaks STA, and almost
    always indicates a wiring mistake. The CLK pin itself, cells on
    the clock network (buffers, ICGs, clock muxes, dividers — anything
    whose output transitively drives a flop CLK), and top-level
    *output* ports (forwarding a clock off-chip) are intentionally
    not flagged.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []

    # Build the set of net bits that act as clocks: union of every
    # flop's CLK pin and every bit covered by an SDC create_clock
    # port.
    clock_bits: set[Bit] = set()
    for f in ctx.flops:
        if isinstance(f.clk, int):
            clock_bits.add(f.clk)
    # An abstracted instance's clock pins are the CLK of its flops in the
    # flattened design (rtl-buddy-cdc#402).
    clock_bits.update(ctx.boundary_clock_sinks.values())
    # An abstracted block's output that carries one of its clock pins
    # combinationally is that clock in the parent (rtl-buddy-cdc#408).
    clock_out_labels: dict[Bit, str] = {}
    for label, facts in ctx.boundary_pin_facts.items():
        if not facts.clock_out:
            continue
        inst, _, pin = label.rpartition(".")
        for b in module.cells[inst].connections.get(pin, ()):
            if isinstance(b, int):
                clock_bits.add(b)
                clock_out_labels[b] = (
                    f"{label} (clock pin "
                    f"{', '.join(f'{inst}.{c}' for c in facts.clock_out)})"
                )
    if clock_spec is not None:
        for clk in clock_spec.clocks.values():
            for port_name in clk.ports:
                port = module.ports.get(port_name)
                if port is None:
                    continue
                for b in port.bits:
                    if isinstance(b, int):
                        clock_bits.add(b)
    if not clock_bits:
        return violations

    # Map each clock bit to a human-readable label, preferring the
    # top-level port name where applicable.
    def _label(bit: Bit) -> str:
        port = module.port_of_bit(bit)
        if port is not None:
            return port.name
        return clock_out_labels.get(bit, f"net@{bit}")

    # Compute the clock-distribution network once: every cell whose
    # output eventually feeds some flop CLK is exempt.
    clock_net_cells = ctx.clock_network_cells

    # Walk every cell connection and report each (clock_bit, cell, pin)
    # triple where the bit appears on a non-CLK input pin. We dedupe
    # at the (bit, cell, pin) granularity so a multi-bit pin reporting
    # the same clock once doesn't blow up to N violations.
    # FIX 4 (soundness audit of #259): the CDC-008 exemption for a
    # blackbox boundary instance is per-CLOCK-PIN, not per-instance. A
    # clock on the instance's clock pin is legitimate distribution into
    # the opaque subtree, but a clock wired into a genuine DATA input of
    # the blackbox is still a clock-as-data bug the flattened design
    # would report — so only the traced clock pins are exempt.
    is_blackbox_inst = {
        cell.name: (
            cell.type in ctx.boundary_modules or cell.type in ctx.blackbox_modules
        )
        for cell in module.cells.values()
    }
    seen: set[tuple[Bit, str, str]] = set()
    for cell in module.cells.values():
        if cell.name in clock_net_cells:
            continue
        # Per-instance clock-pin exemption set for a blackbox boundary
        # cell. When the caller supplied a traced map (``boundary_clock_pins``)
        # we use the instance's entry; otherwise we fall back to the name
        # allow-list so legacy callers that exempt by module type still
        # behave (whole-instance exemption is *retired* — a data pin now
        # fires regardless of how the instance was abstracted).
        bb_clock_pins: frozenset[str] | None = None
        if is_blackbox_inst.get(cell.name):
            bb_clock_pins = ctx.boundary_clock_pins.get(cell.name)
            if bb_clock_pins is None:
                bb_clock_pins = _BLACKBOX_CLOCK_PIN_NAMES
        # Gate-level FF cells ($_DFF_*, $_DFFE_*, etc.) carry the
        # clock on pin ``C`` instead of ``CLK``; exempt that pin
        # too when the cell is a flop. Without this exemption,
        # CDC-008 false-fires on every gate-level flop in the
        # netlist (see rtl-buddy-cdc#194).
        ff_cell = is_ff_cell(cell.type)
        for port_name, bits in cell.connections.items():
            # An output pin drives the clock net rather than reading it —
            # a blackbox's forwarded ``clk_out`` is the clock's source, not
            # a use of it as data (rtl-buddy-cdc#344).
            if port_name == "CLK" or cell.is_output_pin(port_name):
                continue
            if ff_cell and port_name == "C":
                continue
            if bb_clock_pins is not None and port_name in bb_clock_pins:
                # This blackbox pin is a clock pin — distribution, not
                # data. A non-clock (data) pin falls through and fires.
                continue
            for idx, b in enumerate(bits):
                if not isinstance(b, int) or b not in clock_bits:
                    continue
                key = (b, cell.name, port_name)
                if key in seen:
                    continue
                seen.add(key)
                violations.append(
                    Violation(
                        rule_id="CDC-008",
                        severity="error",
                        message=(
                            f"clock signal {_label(b)} used as data: "
                            f"connected to {cell.name}.{port_name}[{idx}] "
                            f"(cell type {cell.type})"
                        ),
                        cell_name=cell.name,
                    )
                )
    return violations


# Explicit control-pin map for CDC-010. Covers the cell types whose
# control-pin name is fixed by Yosys's own definitions:
#
# - Higher-level parametric cells (phase 1): ``$mux``, ``$dffe``,
#   ``$dlatch``.
# - Yosys gate-level primitives emitted by ``simplemap`` / ``abc``
#   (phase 3): ``$_DLATCH_*``, ``$_MUX_`` family, ``$_DFFE_*`` /
#   ``$_SDFFE_*`` families. The ``$_DFFE`` / ``$_SDFFE`` / ``$_DLATCH``
#   prefixes are handled by the prefix paths below so we don't have
#   to enumerate every polarity / reset-shape variant.
#
# Vendor library cells (``ICG_*``, ``CKMUX2_*``) are intentionally
# *not* enumerated here — the namespace is too large and varies per
# library. The heuristic fallback below catches the common
# enable-style names; vendor-specific outliers should be added here
# in a follow-up rather than expanding the heuristic.
_CDC_010_CONTROL_PINS: dict[str, frozenset[str]] = {
    # Higher-level Yosys cells (phase 1).
    "$mux": frozenset({"S"}),
    "$dffe": frozenset({"EN"}),
    "$dlatch": frozenset({"EN"}),
    # Gate-level mux family. Yosys's ``$_MUX{4,8,16}_`` carry their
    # selects on consecutive letters starting at ``S``.
    "$_MUX_": frozenset({"S"}),
    "$_NMUX_": frozenset({"S"}),
    "$_MUX4_": frozenset({"S", "T"}),
    "$_MUX8_": frozenset({"S", "T", "U"}),
    "$_MUX16_": frozenset({"S", "T", "U", "V"}),
}

# Case-insensitive input-pin names treated as control pins for cells
# that aren't in the explicit map. Conservative — these are the
# enable-style names that almost always indicate an ICG / clock-gate
# control input on tech-mapped library cells. Mux-style select names
# (``S`` / ``SEL`` / numbered variants) are *not* heuristic targets:
# they collide with too many non-control pins on unrelated cells, so
# mux shapes have to be in the explicit map above.
#
# Rationale for each:
#   ``E``     — Yosys gate-level latch / enable-flop convention
#               (``$_DLATCH_P_.E``, ``$_DFFE_*.E``).
#   ``EN``    — most-common SV / library enable-pin name.
#   ``CE``    — clock-enable (``CE`` = "Clock Enable"), classic
#               flip-flop and ICG nomenclature.
#   ``GATE``  — ICG library cells (e.g. ``GATE`` on TSMC-style ICGs).
#   ``SE``    — scan-enable, often wired into a clock gate's enable
#               path on tech-mapped designs (DFT bypass).
_CDC_010_HEURISTIC_PINS: frozenset[str] = frozenset({"E", "EN", "CE", "GATE", "SE"})


def _control_pins_for(cell: Cell, *, use_heuristic: bool = True) -> frozenset[str]:
    """Control-pin names for a clock-network cell.

    A *control pin* is a non-clock input whose transition can chop
    the cell's output clock — the select on a clock mux (``$mux.S``,
    ``$_MUX_.S``), the enable on an integrated clock gate
    (``$dffe.EN``, ``$dlatch.EN``, ``$_DLATCH_P_.E``,
    ``$_DFFE_*.E``), or the analogous pin on a tech-mapped library
    cell.

    Resolution order:

    1. **Explicit map** (:data:`_CDC_010_CONTROL_PINS`) for
       higher-level Yosys cells (phase 1) and the gate-level mux
       family (phase 3).
    2. **Type-name path** for the Yosys gate-level latch and
       enable-flop families: any cell type that
       :func:`cells.parse_gate_storage_cell` decodes with an ``E``
       pin (``$_DLATCH*``, ``$_DFFE_``, ``$_SDFFE_``, ``$_SDFFCE_``,
       ``$_DFFSRE_``, ``$_ALDFFE_``) reports ``E`` as the control
       pin. Avoids enumerating the polarity-/reset-/set-shape variant
       explosion (``$_DFFE_PP0P_`` and friends).
    3. **Heuristic fallback** (when ``use_heuristic`` is True, the
       default): scan the cell's input pins for names matching
       :data:`_CDC_010_HEURISTIC_PINS` case-insensitively. Designed
       to catch the enable-style pin names common to standard-cell
       ICG library cells (``ICG_*``, vendor-specific names) without
       needing a per-library cell map.

    Buffers / inverters / AND-tree gates ($buf / $not / $_AND_ /
    …) fall through every step and return the empty set — their
    output is a function of all inputs, none of which gate the
    clock-network signal in a way that produces a glitch when
    transitioned mid-cycle.
    """
    explicit = _CDC_010_CONTROL_PINS.get(cell.type)
    if explicit is not None:
        return explicit
    # Yosys gate-level latch / enable-flop families, decoded from the
    # type name instead of enumerating $_DFFE_PP0P_, $_DFFE_NP1N_,
    # etc. — every variant with an enable carries it on ``E``.
    gate = parse_gate_storage_cell(cell.type)
    if gate is not None and gate.enable_polarity is not None:
        return frozenset({"E"})
    if not use_heuristic:
        return frozenset()
    matches: set[str] = set()
    for port_name, bits in cell.connections.items():
        if port_name in _OUTPUT_PINS:
            continue
        if not bits:
            continue
        if port_name.upper() in _CDC_010_HEURISTIC_PINS:
            matches.add(port_name)
    return frozenset(matches)


def _clock_input_domains_for(
    module: Module,
    cell: Cell,
    ctx: _RuleContext,
    clock_spec: ClockSpec | None,
    control_ports: frozenset[str],
) -> set[str]:
    """Set of clock-domain names that drive ``cell``'s non-control inputs.

    Walks backward through combinational cells from every non-control,
    non-output input pin and collects:

    * the clock domain of any flop whose ``Q`` is reached (via
      ``ctx.domains``); and
    * the SDC clock name of any top-level clock port reached directly.

    Empty set means none of the non-control inputs trace back to a
    classifiable clock source — the rule treats that as "can't prove
    async-ness" and stays silent, matching the false-negative-biased
    posture of CDC-009 / CDC-011.
    """
    domains: set[str] = set()
    seen: set[Bit] = set()
    frontier: list[tuple[Bit, int]] = []
    # Built on the first port bit reached: a port typed bit by bit
    # (rtl-buddy-cdc#394) contributes the clock of the bit reached.
    typing: PortTyping | None = None
    for port_name, bits in cell.connections.items():
        if port_name in _OUTPUT_PINS or port_name in control_ports:
            continue
        for b in bits:
            if isinstance(b, int):
                frontier.append((b, 0))

    max_depth = 12
    while frontier:
        nxt: list[tuple[Bit, int]] = []
        for bit, depth in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            drv = ctx.bit_drivers.get(bit)
            if drv is None:
                if clock_spec is None:
                    continue
                if typing is None:
                    typing = _port_typing(ctx, module, clock_spec)
                clk = typing.clock_of_net_bit(bit)
                if clk is not None:
                    domains.add(clk)
                continue
            src_cell_name, out_port, _idx = drv
            if out_port == "Q":
                src_clk = ctx.domains.get(src_cell_name)
                if src_clk is not None:
                    domains.add(src_clk)
                continue
            if depth >= max_depth:
                continue
            src_cell = module.cells[src_cell_name]
            for in_port, in_bits in src_cell.connections.items():
                if in_port in _OUTPUT_PINS:
                    continue
                for b in in_bits:
                    if isinstance(b, int):
                        nxt.append((b, depth + 1))
        frontier = nxt
    return domains


def check_cdc_010(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001 — flop-D-pin enumeration doesn't apply
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
    use_heuristic: bool = True,
) -> list[Violation]:
    """CDC-010 — Glitch on the clock network from a wrong-domain control signal.

    Dual of :func:`check_cdc_008`. CDC-008 fires when a clock arrives
    on a data pin; CDC-010 fires when the *control* pin of a clock-
    network cell (a clock mux's ``S``, an ICG's ``EN``) is driven by
    a flop in a clock domain asynchronous to every one of the cell's
    own clock inputs. The async control transition chops the output
    clock — every downstream flop sees a runt edge and the damage is
    not recoverable by any synchronizer at the sink.

    Detection is structural: walk every cell in
    :func:`_clock_network_cells`, take each control pin from
    :func:`_control_pins_for`, backward-walk the control bits via
    :func:`_backward_flop_fanin`, and compare each source flop's
    domain against the cell's own clock-input domains from
    :func:`_clock_input_domains_for`. Fires when the source domain
    is async to *every* clock-input domain — a control flop sharing
    one of the gated clocks is fine, and an SDC ``set_clock_groups``
    declaring the pair synchronous suppresses naturally via
    :meth:`ClockSpec.are_async`.

    Coverage:

    - Yosys higher-level cells (``$mux.S``, ``$dffe.EN``,
      ``$dlatch.EN``) and the gate-level cells emitted by
      ``simplemap`` / ``abc`` (``$_MUX_`` / ``$_MUX{4,8,16}_``,
      ``$_DLATCH_*``, ``$_DFFE_*``, ``$_SDFFE_*``) — see the
      explicit map and prefix paths in :func:`_control_pins_for`.
    - Tech-mapped library cells via a conservative pin-name
      heuristic (``E`` / ``EN`` / ``CE`` / ``GATE`` / ``SE``).
      Pass ``use_heuristic=False`` (CLI:
      ``--cdc-010-no-heuristic``) to disable when the heuristic
      false-positives on a library with conflicting pin naming.

    Severity is ``error``: the glitch propagates to every downstream
    flop and cannot be recovered at the sink.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []

    def _async(a: str, b: str) -> bool:
        if clock_spec is None:
            return a != b
        # Both are ``ctx.domains`` values (or the crossing's clocks),
        # already canonical clock names since rtl-buddy-cdc#358:
        # renaming them through ``clock_for_port`` again would map a
        # clock named after another clock's port to the wrong clock.
        return clock_spec.are_async(a, b)

    seen: set[tuple[str, str, str]] = set()
    traced_controls = (
        ctx.clock_network_events[1]
        if clock_spec is not None and ctx.clock_spec is clock_spec
        else {}
    )

    for cell, control_ports in _clock_control_cells(
        module, ctx, traced_controls, use_heuristic=use_heuristic
    ):
        cell_name = cell.name
        cell_clock_domains: set[str] | None = None
        for ctrl_port in sorted(control_ports):
            ctrl_bits = cell.connections.get(ctrl_port, ())
            if not ctrl_bits:
                continue
            if ctx.user_glitchless_mux_bits and any(
                isinstance(b, int) and b in ctx.user_glitchless_mux_bits
                for b in ctrl_bits
            ):
                # User-vouched glitchless mux: the cross-coupled-latch
                # shape around this select makes an async select safe;
                # the rule's standard "synchronise the select" fix
                # advice would actually break the glitchless property.
                continue
            ctrl_fanin = _backward_flop_fanin(module, ctrl_bits, ctx.bit_drivers)
            if not ctrl_fanin:
                # Control driven by a top-level port or a constant —
                # same posture RDC-001 takes for ARST sourced from ports.
                continue
            if cell_clock_domains is None:
                cell_clock_domains = _clock_input_domains_for(
                    module, cell, ctx, clock_spec, control_ports
                )
            if not cell_clock_domains:
                # Cell's own clock-input domains aren't classifiable
                # (e.g. inputs sit behind unmapped library cells). Stay
                # silent rather than fire blind.
                continue
            for src_flop in sorted(ctrl_fanin):
                src_clk = ctx.domains.get(src_flop)
                if src_clk is None:
                    continue
                if src_clk in cell_clock_domains:
                    continue
                if not all(_async(src_clk, d) for d in cell_clock_domains):
                    continue
                key = (cell_name, ctrl_port, src_flop)
                if key in seen:
                    continue
                seen.add(key)
                violations.append(
                    Violation(
                        rule_id="CDC-010",
                        severity="error",
                        message=(
                            f"clock-network cell {cell_name} "
                            f"({cell.type}) control pin {ctrl_port} is "
                            f"driven by flop {src_flop} in domain "
                            f"{src_clk}, asynchronous to the cell's "
                            f"clock-input domain(s) "
                            f"({sorted(cell_clock_domains)}); an async "
                            f"control transition can chop the output "
                            f"clock into runt pulses on every "
                            f"downstream flop. Synchronize {src_flop} "
                            f"into one of the gated-clock domains, or "
                            f"use a glitch-free clock-mux library cell."
                        ),
                        cell_name=cell_name,
                    )
                )
    violations.extend(_cdc_010_boundary(module, ctx, _async))
    return violations


def _clock_control_cells(
    module: Module,
    ctx: _RuleContext,
    traced_controls: Mapping[str, frozenset[Bit]],
    *,
    use_heuristic: bool = True,
) -> list[tuple[Cell, frozenset[str]]]:
    """Every clock-network cell with its control pins, in name order.

    The control pins are :func:`_control_pins_for`'s, except on a gate
    or a latch the clock walk resolved through: there they are the legs
    the walk read as not the clock (``traced_controls``, the walk's
    ``on_clock_control`` events; rtl-buddy-cdc#408) — a raw ``$and``
    gate has no named control pin, and a latch ICG takes its enable on
    ``D`` with the clock on ``EN``. Cells with no control pin are left
    out.
    """
    out: list[tuple[Cell, frozenset[str]]] = []
    for cell_name in sorted(ctx.clock_network_cells):
        cell = module.cells[cell_name]
        control_ports = _control_pins_for(cell, use_heuristic=use_heuristic)
        if cell.type in _GATE_TYPES or is_latch_cell(cell.type):
            traced = traced_controls.get(cell_name)
            if traced:
                control_ports = frozenset(
                    port
                    for port, bits in cell.connections.items()
                    if not cell.is_output_pin(port) and any(b in traced for b in bits)
                )
        if control_ports:
            out.append((cell, control_ports))
    return out


def _cdc_010_boundary(
    module: Module, ctx: _RuleContext, is_async: Callable[[str, str], bool]
) -> list[Violation]:
    """CDC-010 at an abstracted block's input pin that drives a clock
    mux select or a clock-gate enable inside the block
    (:attr:`PinFacts.clock_controls`, rtl-buddy-cdc#408): the flops
    driving the pin in the parent are the control's fanin the flat rule
    walks to."""
    out: list[Violation] = []
    for label, facts in sorted(ctx.boundary_pin_facts.items()):
        if not facts.clock_controls:
            continue
        inst, _, pin = label.rpartition(".")
        bits = tuple(
            b for b in module.cells[inst].connections.get(pin, ()) if isinstance(b, int)
        )
        if ctx.user_glitchless_mux_bits and any(
            b in ctx.user_glitchless_mux_bits for b in bits
        ):
            continue
        fanin = _backward_flop_fanin(module, bits, ctx.bit_drivers)
        for inner, clock_domains in facts.clock_controls:
            for src_flop in sorted(fanin):
                src_clk = ctx.domains.get(src_flop)
                # An unclassifiable cell (no clock-input domain) stays
                # silent, as the flat rule does.
                if (
                    src_clk is None
                    or not clock_domains
                    or src_clk in clock_domains
                    or not all(is_async(src_clk, d) for d in clock_domains)
                ):
                    continue
                out.append(
                    Violation(
                        rule_id="CDC-010",
                        severity="error",
                        message=(
                            f"clock-network cell {inst}.{inner} inside "
                            f"abstracted block {inst} takes its control from "
                            f"pin {label}, driven by flop {src_flop} in domain "
                            f"{src_clk}, asynchronous to the cell's "
                            f"clock-input domain(s) ({sorted(clock_domains)}); "
                            f"an async control transition can chop the output "
                            f"clock into runt pulses on every downstream flop. "
                            f"Synchronize {src_flop} into one of the "
                            f"gated-clock domains, or use a glitch-free "
                            f"clock-mux library cell."
                        ),
                        cell_name=inst,
                    )
                )
    return out


def _deasserting_reset_sync_members(ctx: _RuleContext) -> frozenset[str]:
    """Members of ``ctx.reset_synchronizers`` that synchronise a reset
    correctly: user-marked ``(* reset_sync *)`` flops, and the flops of
    every structural chain whose head ``D`` is the deassertion value of
    the chain's reset polarity (the test RDC-007 applies; a chain that
    fails it is a one-shot, not a synchroniser). RDC-001 exempts these
    from the foreign-domain reset check (rtl-buddy-cdc#367).
    """
    good: set[str] = set(ctx.reset_sync_flop_names)
    for chain in ctx.reset_sync_chains:
        deassert_bit = "0" if chain.polarity == "high" else "1"
        if _trailing_bit(chain.head_d_constant) == deassert_bit:
            good.update(chain.flops)
    return frozenset(good & ctx.reset_synchronizers)


# Coarse pin name per :data:`~rtl_buddy_cdc.flops.ResetRole`, for messages
# (gate-level ``R`` / ``S`` / ``L`` read as the pin they implement).
_ASYNC_PIN_LABEL: dict[str, str] = {
    "arst": "ARST",
    "clr": "CLR",
    "set": "SET",
    "aload": "ALOAD",
    "srst": "SRST",
}


def check_rdc_001(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-001 — Reset crossing without a reset synchronizer.

    Renamed from CDC-007 in #107 as the rule joins the RDC (Reset
    Domain Crossing) family. Existing waivers written against
    ``CDC-007`` continue to suppress via the alias map in
    :mod:`rtl_buddy_cdc.waivers`.

    Fires when a flop's asynchronous reset pin (``ARST``) is driven by
    another flop sitting in a *different* asynchronous clock domain.
    The classic safe pattern is "async-assert, sync-deassert": the
    reset is asserted immediately but its deassertion is filtered
    through a 2FF chain on the destination clock — and crucially, the
    reset signal itself originates from a top-level pin or from a
    reset synchronizer in the *destination* domain, not from a flop in
    a foreign domain.

    Reset signals coming from top-level ports are intentionally
    accepted (they're the user's responsibility to drive correctly,
    e.g. the reset synchronizer's ARST input).

    Every asynchronous control pin counts, not only ``ARST``
    (rtl-buddy-cdc#383): the ``CLR`` and ``SET`` of a set / clear flop
    and the ``ALOAD`` of an async-load flop (``R`` / ``S`` / ``L`` at gate
    level) release asynchronously to the flop's clock just the same.

    The flops of a reset synchroniser are exempt (rtl-buddy-cdc#367):
    taking a foreign-domain reset on their own async pin is exactly what
    an async-assert / sync-deassert synchroniser is for, and the reset
    it produces is what the rest of the destination domain should use.
    "Synchroniser" means a member of ``ctx.reset_synchronizers`` (the set
    RDC-002..-006 / -008 skip) that is either user-marked
    ``(* reset_sync *)`` or in a structural chain whose head loads the
    *deassertion* value (:func:`_deasserting_reset_sync_members`). A
    single flop, a chain whose head reloads the asserted value (RDC-007's
    shape) and ordinary flops on the same foreign reset still fire, and
    the finding is reported on, and lists, only the non-exempt flops.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []
    exempt = _deasserting_reset_sync_members(ctx)

    def _async(a: str, b: str) -> bool:
        # If the user supplied an SDC, defer to its clock-groups
        # statement. Without an SDC every distinct domain is treated
        # as asynchronous (conservative — surfaces possible issues).
        if clock_spec is None:
            return a != b
        # Both are ``ctx.domains`` values (or the crossing's clocks),
        # already canonical clock names since rtl-buddy-cdc#358:
        # renaming them through ``clock_for_port`` again would map a
        # clock named after another clock's port to the wrong clock.
        return clock_spec.are_async(a, b)

    # Collect ARST → (foreign source flop) edges. Group by
    # (src_flop_name, dst_clk) so a single async source feeding many
    # destination flops in the same domain becomes ONE violation that
    # lists every destination — matches how a real reset distribution
    # tree is reviewed.
    edges: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    edge_pins: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    # A source behind an abstracted block's output pin (rtl-buddy-cdc#405).
    boundary_srcs: set[str] = set()
    for f in ctx.flops:
        controls = flop_async_controls(f.cell)
        if not controls:
            continue
        if f.cell.name in exempt:
            continue  # reset-synchroniser stage: synchronising this reset (#367)
        my_clk = ctx.domains.get(f.cell.name)
        if my_clk is None:
            continue
        for pin in controls:
            sources = _backward_sources(module, pin.bits, ctx)
            for src_name, (src_clk, is_boundary) in sources.items():
                if src_clk is None or src_clk == my_clk:
                    continue
                if not _async(my_clk, src_clk):
                    continue
                if is_boundary:
                    boundary_srcs.add(src_name)
                edges[(src_name, src_clk, my_clk)].append(f.cell.name)
                edge_pins[(src_name, src_clk, my_clk)].add(_ASYNC_PIN_LABEL[pin.role])
    # Flops inside an abstracted block whose async reset arrives on one of
    # its input pins (rtl-buddy-cdc#405).
    for fact, _bit, sources in _boundary_reset_arrivals(module, ctx, _ASYNC_LABELS):
        if fact.exempt:
            continue
        label, flop, my_clk = fact.pin, fact.flop, fact.clock
        for src_name, (src_clk, is_boundary) in sources.items():
            if src_clk is None or src_clk == my_clk or not _async(my_clk, src_clk):
                continue
            if is_boundary:
                boundary_srcs.add(src_name)
            edges[(src_name, src_clk, my_clk)].append(flop)
            edge_pins[(src_name, src_clk, my_clk)].add(label)

    for (src_name, src_clk, dst_clk), dst_flops in edges.items():
        pins = "/".join(sorted(edge_pins[(src_name, src_clk, dst_clk)]))
        dsts = sorted(set(dst_flops))
        # Choose representative cell for source-location reporting:
        # the first destination (alphabetically) — the source flop's
        # location would also work, but the destination is what the
        # user has to fix.
        repr_cell = dsts[0]
        if len(dsts) == 1:
            dst_desc = f"destination flop: {dsts[0]}"
        else:
            dst_desc = (
                f"{len(dsts)} destination flops share this source "
                f"(reset distribution tree): "
                f"{', '.join(dsts[:3])}" + (", ..." if len(dsts) > 3 else "")
            )
        violations.append(
            Violation(
                rule_id="RDC-001",
                severity="error",
                message=(
                    f"async reset crossing: flop(s) in clk={dst_clk} "
                    f"have {pins} driven by "
                    f"{_source_desc(src_name, src_name in boundary_srcs)} from a "
                    f"different domain (clk={src_clk}); add a reset "
                    f"synchronizer in the {dst_clk} domain. {dst_desc}"
                ),
                cell_name=repr_cell,
            )
        )
    return violations


def _folded_srst_selects(
    flop: Flop,
    module: Module,
    bit_drivers: dict[Bit, tuple[str, str, int]],
    reader_counts: dict[Bit, int],
) -> tuple[Bit, ...]:
    """The selects of the reset muxes on ``flop``'s ``D`` that ``opt_dff``
    folds into a synchronous-reset pin (rtl-buddy-cdc#383).

    ``if (r) q <= 0; else q <= d;`` is, after ``proc``, a ``$mux`` on
    ``D`` with one constant leg; ``opt_dff`` turns it into an ``$sdff``
    with ``SRST = r``, whatever ``r`` is. This reads the ``proc`` form the
    way ``opt_dff`` does, lane by lane, so a rule keyed on the reset pin
    (RDC-003) gives both forms the same verdict:

    - each lane walks back from ``D`` through 2:1 muxes (``$mux`` /
      ``$_MUX_``) with a 1-bit select whose output lane has no reader but
      the next step;
    - a mux with one leg the lane's own ``Q`` is an enable (``opt_dff``
      makes it ``EN``) and is stepped through, unless a reset was already
      collected in front of it: a reset over an enable and a second one
      under it cannot share one pin;
    - a mux with exactly one leg the constant ``0`` or ``1`` is a reset:
      its select is collected and the walk continues on the other leg;
    - anything else ends the lane.

    Empty for a flop with an asynchronous control: there is no Yosys flop
    cell with both, so ``opt_dff`` leaves the mux on ``D``.
    """
    if flop_async_controls(flop.cell):
        return ()
    q = tuple(flop.q)
    d = tuple(flop.d)
    if len(q) != len(d):
        return ()
    selects: dict[Bit, None] = {}
    for d_bit, q_bit in zip(d, q, strict=True):
        bit = d_bit
        took_reset = False
        for _ in range(8):
            drv = bit_drivers.get(bit) if isinstance(bit, int) else None
            if drv is None or drv[1] != "Y" or reader_counts.get(bit, 0) != 1:
                break
            cell = module.cells.get(drv[0])
            if cell is None or cell.type not in MUX2_TYPES:
                break
            sel = cell.connections.get("S", ())
            a_bits = cell.connections.get("A", ())
            b_bits = cell.connections.get("B", ())
            idx = drv[2]
            if len(sel) != 1 or idx >= len(a_bits) or idx >= len(b_bits):
                break
            a, b = a_bits[idx], b_bits[idx]
            if q_bit in (a, b):
                if took_reset:
                    break
                bit = b if a == q_bit else a
                continue
            a_const, b_const = a in ("0", "1"), b in ("0", "1")
            if a_const == b_const:
                break
            selects[sel[0]] = None
            took_reset = True
            bit = b if a_const else a
    return tuple(selects)


def check_rdc_003(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-003 — Sync reset crossing without a reset synchroniser.

    Fires when a flop's synchronous reset pin (``SRST``) is driven —
    directly or through combinational logic — by a flop sitting in a
    different asynchronous clock domain. A sync reset is sampled on
    the destination clock's rising edge; if the upstream signal lives
    in a foreign async clock domain the sample can be metastable on
    the cycle the source flop changes.

    Detection is the SRST analogue of RDC-001's ARST walk: backward
    fanin from the ``SRST`` pin through combinational cells; any
    reached flop in a different async clock domain produces an edge.
    Edges are grouped by ``(src_flop, src_clk, dst_clk)`` so a single
    foreign-domain source feeding many sync-reset consumers becomes
    one finding (mirroring RDC-001's reset-tree grouping).

    The ``proc`` form of the same reset — a constant-leg ``$mux`` on
    ``D`` — counts as well (rtl-buddy-cdc#383), exactly where ``opt_dff``
    would fold it into ``SRST`` (:func:`_folded_srst_selects`), so the two
    netlist forms agree. The crossing that arrives through the reset is
    also reported by the CDC rules (CDC-001 / CDC-003 / CDC-012 …) as it
    is on the ``SRST`` pin: RDC-003 names the reset, the CDC rule the
    crossing.

    The classic fix is a 2FF reset synchroniser in the destination
    clock domain between the foreign source and the consumer; that
    breaks the cross-domain path so the immediate ``SRST`` driver is
    a same-domain flop.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)

    def _async(a: str, b: str) -> bool:
        if clock_spec is None:
            return a != b
        # Both are ``ctx.domains`` values (or the crossing's clocks),
        # already canonical clock names since rtl-buddy-cdc#358:
        # renaming them through ``clock_for_port`` again would map a
        # clock named after another clock's port to the wrong clock.
        return clock_spec.are_async(a, b)

    edges: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    via_mux: dict[tuple[str, str, str], bool] = defaultdict(bool)
    boundary_srcs: set[str] = set()
    for f in ctx.flops:
        srst_bits = flop_reset_bits(f.cell, "srst")
        mux_selects = _folded_srst_selects(
            f, module, ctx.bit_drivers, ctx.reader_counts
        )
        if not srst_bits and not mux_selects:
            continue
        my_clk = ctx.domains.get(f.cell.name)
        if my_clk is None:
            continue
        for bits, is_mux in ((srst_bits, False), (mux_selects, True)):
            if not bits:
                continue
            sources = _backward_sources(module, bits, ctx)
            for src_name, (src_clk, is_boundary) in sources.items():
                if src_clk is None or src_clk == my_clk:
                    continue
                if not _async(my_clk, src_clk):
                    continue
                if is_boundary:
                    boundary_srcs.add(src_name)
                key = (src_name, src_clk, my_clk)
                edges[key].append(f.cell.name)
                via_mux[key] |= is_mux
    # Flops inside an abstracted block whose sync reset arrives on one of
    # its input pins (rtl-buddy-cdc#405).
    for fact, _bit, sources in _boundary_reset_arrivals(
        module, ctx, frozenset({"SRST"})
    ):
        flop, my_clk = fact.flop, fact.clock
        for src_name, (src_clk, is_boundary) in sources.items():
            if src_clk is None or src_clk == my_clk or not _async(my_clk, src_clk):
                continue
            if is_boundary:
                boundary_srcs.add(src_name)
            edges[(src_name, src_clk, my_clk)].append(flop)

    violations: list[Violation] = []
    for (src_name, src_clk, dst_clk), dst_flops in edges.items():
        reset_desc = (
            "a sync reset (reset mux on D, SRST once folded)"
            if via_mux[(src_name, src_clk, dst_clk)]
            else "SRST"
        )
        dsts = sorted(set(dst_flops))
        repr_cell = dsts[0]
        if len(dsts) == 1:
            dst_desc = f"destination flop: {dsts[0]}"
        else:
            dst_desc = (
                f"{len(dsts)} destination flops share this source "
                f"(reset distribution tree): "
                f"{', '.join(dsts[:3])}" + (", ..." if len(dsts) > 3 else "")
            )
        violations.append(
            Violation(
                rule_id="RDC-003",
                severity="error",
                message=(
                    f"sync reset crossing: flop(s) in clk={dst_clk} have "
                    f"{reset_desc} driven by "
                    f"{_source_desc(src_name, src_name in boundary_srcs)} from a "
                    f"different "
                    f"async domain (clk={src_clk}); the sync reset is "
                    f"sampled on the destination clock and the cross-"
                    f"domain source may produce metastability. Add a 2FF "
                    f"reset synchroniser in the {dst_clk} domain. "
                    f"{dst_desc}"
                ),
                cell_name=repr_cell,
            )
        )
    return violations


def _comb_async_controls(rd: ResetDomain) -> list[AsyncControl]:
    """``rd``'s asynchronous control pins whose signal is combinational
    logic (RDC-004 / -005 / -006's subject), in priority order."""
    return [c for c in rd.controls if c.source.source == "comb" and c.bits]


def _live_mux_driver(
    module: Module, bit: Bit, drivers: dict[Bit, tuple[str, str, int]]
) -> Cell | None:
    """The mux driving ``bit`` if it selects between live signals, else
    ``None`` (also for a mux whose data legs are all constants: that is
    logic of its select, rtl-buddy-cdc#354)."""
    drv = drivers.get(bit) if isinstance(bit, int) else None
    if drv is None:
        return None
    cell = module.cells.get(drv[0])
    if cell is None or cell.type not in MUX_PINS:
        return None
    if _is_constant_leg_mux_bit(cell, drv[2]):
        return None
    return cell


def _async_pin_phrase(rd: ResetDomain, pins: Sequence[AsyncControl]) -> str:
    """``"reset pin"`` for a flop with one asynchronous control, else the
    pins by name (``"SET pin"``, ``"CLR/SET pins"``)."""
    if len(rd.controls) <= 1:
        return "reset pin"
    names = "/".join(_ASYNC_PIN_LABEL[c.pin.role] for c in pins)
    return f"{names} pin" if len(pins) == 1 else f"{names} pins"


def check_rdc_004(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-004 — Reset driven by combinational logic with no synchroniser.

    Fires when a flop's async reset pin is driven by combinational
    logic (an ``$and`` / ``$or`` / ``$mux`` / etc. output, not a
    flop's ``Q`` and not a top-level port), and the comb's backward
    fanin reaches one or more flops. Comb-gate outputs can glitch
    when the inputs transition near-simultaneously; on an async
    reset pin the transient looks like a real reset assertion.

    Detection:

    * Consumer must be async-reset (``$adff*`` / ``$aldff*`` /
      ``$dffsr*``) — sync resets sample the gate on the clock edge,
      so glitches shorter than a cycle are filtered.
    * :func:`rtl_buddy_cdc.reset_domain.assign_reset_domains` must
      classify the reset source as ``"comb"`` (the immediate driver
      is a non-``Q`` cell output).
    * Backward fanin from the reset pin must reach at least one flop.
      Pure-port comb (e.g. ``rst_a_n & test_mode_n``) is accepted —
      those signals are the user's responsibility to drive cleanly.

    Suppressed when the consumer is recognised as a reset-synchroniser
    chain member by :func:`find_reset_synchronizers` (intentional
    comb-on-reset patterns inside a vetted sync stage stay silent).

    Every asynchronous control pin is checked (``ResetDomain.controls``,
    rtl-buddy-cdc#383), each on the signal it acts on: the buffer mux and
    the set / clear priority term Yosys builds around a set / clear
    flop's ``CLR`` and ``SET`` are not logic on the reset
    (:func:`~rtl_buddy_cdc.reset_domain.effective_control_bit`), so a
    ``CLR`` that is a buffered register is RDC-001's, not this rule's.
    One finding per flop.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    reset_domains = ctx.reset_domains
    recognised_syncs = ctx.reset_synchronizers

    violations: list[Violation] = []
    for f in ctx.flops:
        if f.cell.name in recognised_syncs:
            continue
        rd = reset_domains.get(f.cell.name)
        if rd is None:
            continue
        fanin_flops: set[str] = set()
        pins: list[AsyncControl] = []
        for ctl in _comb_async_controls(rd):
            got = _backward_flop_fanin(module, ctl.bits, ctx.bit_drivers)
            if got:
                fanin_flops |= got
                pins.append(ctl)
        if not fanin_flops:
            # Pure comb-of-ports — the user's responsibility, not a
            # CDC concern. Keeps the noise floor low on designs that
            # legitimately AND two external reset ports.
            continue
        flop_list = sorted(fanin_flops)[:3]
        flop_desc = ", ".join(flop_list) + ("..." if len(fanin_flops) > 3 else "")
        violations.append(
            Violation(
                rule_id="RDC-004",
                severity="error",
                message=(
                    f"reset driven by combinational logic: flop "
                    f"{f.cell.name}'s {_async_pin_phrase(rd, pins)} is the output of "
                    f"combinational gate(s) fed by flop(s) "
                    f"{flop_desc}. Comb-gate outputs can glitch when "
                    f"inputs transition asynchronously, causing "
                    f"spurious reset assertions. Register the comb "
                    f"output on the consumer's clock before using as "
                    f"a reset."
                ),
                cell_name=f.cell.name,
            )
        )
    # Flops inside an abstracted block whose async reset arrives on one of
    # its pins through a gate — inside the block, or in front of the pin
    # (rtl-buddy-cdc#405) — with registers behind it in the parent.
    by_flop: dict[str, tuple[set[str], set[str]]] = {}
    for fact, bit, sources in _boundary_reset_arrivals(module, ctx, _ASYNC_LABELS):
        if fact.reset_sync or not sources:
            continue
        if not (fact.comb or _comb_in_front(bit, module, ctx)):
            continue
        seen_pins, srcs = by_flop.setdefault(fact.flop, (set(), set()))
        seen_pins.add(fact.pin)
        srcs.update(sources)
    for flop, (pins_seen, srcs) in sorted(by_flop.items()):
        listed = sorted(srcs)[:3]
        flop_desc = ", ".join(listed) + ("..." if len(srcs) > 3 else "")
        pin_desc = "/".join(sorted(pins_seen))
        violations.append(
            Violation(
                rule_id="RDC-004",
                severity="error",
                message=(
                    f"reset driven by combinational logic: flop "
                    f"{flop}'s {pin_desc} pin is the output of "
                    f"combinational gate(s) fed by flop(s) "
                    f"{flop_desc}. Comb-gate outputs can glitch when "
                    f"inputs transition asynchronously, causing "
                    f"spurious reset assertions. Register the comb "
                    f"output on the consumer's clock before using as "
                    f"a reset."
                ),
                cell_name=flop.rpartition(".")[0] or flop,
            )
        )
    return violations


def _comb_in_front(bit: Bit, module: Module, ctx: _RuleContext) -> bool:
    """True iff a combinational gate drives ``bit``, looking through
    single-input buffers / inverters (which only rename a reset)."""
    seen: set[Bit] = set()
    while isinstance(bit, int) and bit not in seen:
        seen.add(bit)
        drv = ctx.bit_drivers.get(bit)
        if drv is None or drv[1] == "Q":
            return False
        cell = module.cells[drv[0]]
        if cell.type not in _CDC_006_WIRE_TYPES:
            return True
        a = cell.connections.get("A", ())
        if len(a) != 1:
            return True
        bit = a[0]
    return False


def check_rdc_005(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-005 — Multiple reset sources converging on a flop without muxing.

    Fires when a flop's async reset pin is the output of comb logic
    whose backward fanin reaches two or more distinct **top-level
    reset ports**, the immediate driver cell is not a ``$mux`` /
    ``$pmux`` (the explicit-muxing exemption), and the fanin
    contains no flops (those go through RDC-004).

    The canonical anti-pattern is ``assign rst_for_flop =
    global_rst_n & block_rst_n;`` — both reset sources are active
    simultaneously, the user can't disable one to isolate the
    other, and the AND has no selection signal making the intent
    unambiguous. The textbook fix is either to mux the two
    sources on a control signal (``selected_rst = sel ? a : b``)
    or to register the combined signal on the local clock.

    Severity ``warning`` — the AND-of-resets pattern is common
    enough in SoC designs that calling it an unambiguous bug
    would be too strong; ``warning`` invites review.

    Suppressed when the consumer is recognised as a reset-
    synchroniser chain member.

    Every asynchronous control pin is checked, each on the signal it acts
    on (see :func:`check_rdc_004`, rtl-buddy-cdc#383): a set / clear
    flop's ``SET = rst_n & ~set_n`` is the priority encoding of two
    separate controls, not two resets converging. One finding per flop.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    reset_domains = ctx.reset_domains
    recognised_syncs = ctx.reset_synchronizers

    violations: list[Violation] = []
    for f in ctx.flops:
        if f.cell.name in recognised_syncs:
            continue
        rd = reset_domains.get(f.cell.name)
        if rd is None:
            continue
        fanin_ports: set[str] = set()
        pins: list[AsyncControl] = []
        for ctl in _comb_async_controls(rd):
            # Immediate-driver exemption: explicit-mux selection of the
            # reset source is the user telling us they intended the
            # multi-source pattern. The exemption only checks the cell
            # whose output IS the reset bit — nested muxes deeper in the
            # fanin are out of scope for v1. A constant-leg mux selects
            # no reset source; it is an inverter / buffer of its select,
            # so it gets no exemption (rtl-buddy-cdc#354).
            if _live_mux_driver(module, ctl.bits[0], ctx.bit_drivers) is not None:
                continue
            # RDC-004 already owns the "fanin reaches flops" case.
            if _backward_flop_fanin(module, ctl.bits, ctx.bit_drivers):
                continue
            ports = _backward_port_fanin(module, ctl.bits, ctx.bit_drivers)
            # Need 2+ distinct ports for this to be a multi-source
            # convergence. A single port through a comb cell is just a
            # polarity flip or a constant fold; not the target shape.
            if len(ports) >= 2:
                fanin_ports |= ports
                pins.append(ctl)
        if not pins:
            continue
        port_list = sorted(fanin_ports)
        violations.append(
            Violation(
                rule_id="RDC-005",
                severity="warning",
                message=(
                    f"multiple reset sources converging without muxing: "
                    f"flop {f.cell.name}'s {_async_pin_phrase(rd, pins)} is the comb-AND/OR "
                    f"of {len(fanin_ports)} top-level reset ports "
                    f"({', '.join(port_list[:3])}"
                    + ("..." if len(port_list) > 3 else "")
                    + "). "
                    "Both sources are active simultaneously and the "
                    "user has no control over which dominates. Add a "
                    "$mux selecting between them on a control signal, "
                    "or register the combined signal on the local "
                    "clock so the reset edge is at least glitch-free."
                ),
                cell_name=f.cell.name,
            )
        )
    # A flop inside an abstracted block whose async reset is a gate over
    # its pins (or a gate in front of one): the compositional pass leaves
    # this rule to the parent, which sees the ports behind the pins
    # (rtl-buddy-cdc#405).
    gated: dict[str, set[str]] = {}
    for fact, bit, sources in _boundary_reset_arrivals(module, ctx, _ASYNC_LABELS):
        if fact.reset_sync or sources:
            continue  # registers behind it: RDC-004's
        in_front = not fact.comb and _comb_in_front(bit, module, ctx)
        if not (fact.comb or in_front):
            continue
        if fact.mux or (
            in_front and _live_mux_driver(module, bit, ctx.bit_drivers) is not None
        ):
            continue
        gated.setdefault(fact.flop, set()).update(
            _backward_port_fanin(module, (bit,), ctx.bit_drivers)
        )
    for flop, fanin_ports in sorted(gated.items()):
        if len(fanin_ports) < 2:
            continue
        port_list = sorted(fanin_ports)
        violations.append(
            Violation(
                rule_id="RDC-005",
                severity="warning",
                message=(
                    f"multiple reset sources converging without muxing: "
                    f"flop {flop}'s reset pin is the comb-AND/OR "
                    f"of {len(fanin_ports)} top-level reset ports "
                    f"({', '.join(port_list[:3])}"
                    + ("..." if len(port_list) > 3 else "")
                    + "). "
                    "Both sources are active simultaneously and the "
                    "user has no control over which dominates. Add a "
                    "$mux selecting between them on a control signal, "
                    "or register the combined signal on the local "
                    "clock so the reset edge is at least glitch-free."
                ),
                cell_name=flop.rpartition(".")[0] or flop,
            )
        )
    return violations


def _backward_port_fanin(
    module: Module,
    start_bits: tuple[Bit, ...],
    drivers: dict[Bit, tuple[str, str, int]],
    max_depth: int = 12,
) -> set[str]:
    """Backward BFS through combinational cells; return the set of
    top-level **input port names** reached.

    Mirrors :func:`_backward_flop_fanin` but stops on ports rather
    than ``Q`` outputs. Used by RDC-005 to count distinct external
    reset sources behind a comb cell.
    """
    ports: set[str] = set()
    seen: set[Bit] = set()
    frontier: list[tuple[Bit, int]] = [(b, 0) for b in start_bits if isinstance(b, int)]
    while frontier:
        nxt: list[tuple[Bit, int]] = []
        for bit, depth in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            port = module.port_of_bit(bit)
            if port is not None and port.direction == "input":
                ports.add(port.name)
                continue
            drv = drivers.get(bit)
            if drv is None:
                continue
            cell_name, port_name, _idx = drv
            cell = module.cells[cell_name]
            if port_name == "Q":
                # Reached a flop — RDC-004's domain, not ours.
                continue
            if depth >= max_depth:
                continue
            for in_port, in_bits in cell.connections.items():
                if in_port in _OUTPUT_PINS:
                    continue
                for b in in_bits:
                    if isinstance(b, int):
                        nxt.append((b, depth + 1))
        frontier = nxt
    return ports


def _is_constant_leg_mux_bit(cell: Cell, out_idx: int) -> bool:
    """Whether output bit ``out_idx`` of mux ``cell`` selects only
    between constants, i.e. is a Boolean function of the select pins
    alone (rtl-buddy-cdc#354).

    Every data pin of a :data:`MUX_PINS` cell is a whole number of
    ``len(Y)``-bit words (``$pmux`` ``B`` holds one word per case; the
    gate-level muxes are 1 bit wide), so lane ``out_idx`` of each word
    is the bit that can reach output bit ``out_idx``. Yosys writes
    constants as string bits (``"0"`` / ``"1"`` / ``"x"`` / ``"z"``).
    """
    width = len(cell.connections.get("Y", ()))
    if width == 0:
        return False
    lanes: list[Bit] = []
    for pin in MUX_PINS[cell.type][0]:
        bits = cell.connections.get(pin, ())
        lanes.extend(bits[out_idx::width])
    return bool(lanes) and all(not isinstance(b, int) for b in lanes)


def check_rdc_006(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-006 — Muxed/derived async reset without a local synchroniser.

    Fires when a flop's async reset pin is driven *directly* by a
    ``$mux`` / ``$pmux`` output and the flop is not part of a
    recognised reset-synchroniser chain. RDC-005 deliberately
    exempts the ``$mux`` shape — explicit selection is the user's
    declared intent for which reset source dominates. RDC-006 fills
    the resulting gap: making source selection explicit does not
    make the deassertion edge synchronous to the consumer clock.
    Whichever leg the mux currently selects will deassert
    asynchronously to ``CLK``; the textbook fix is a 2FF reset
    synchroniser between the mux and the downstream consumers.

    Severity ``warning`` — the muxed-reset pattern is common in SoC
    designs that route a chip-level reset through a control
    register, and the local block may legitimately consume an
    upstream-synchronised reset. ``warning`` invites review rather
    than declaring an unambiguous bug.

    The rule is suppressed on:

    * flops recognised as reset-synchroniser stages (their own
      ARST may legitimately be the muxed source — that's the
      sync chain's job),
    * flops marked with ``(* reset_sync *)`` (the user-annotation
      escape hatch, threaded through
      :attr:`_RuleContext.reset_sync_flop_names`).

    Every asynchronous control pin is checked — ``SET`` as well as
    ``CLR`` on a set / clear flop (rtl-buddy-cdc#383, #378) — each on the
    signal it acts on (:func:`check_rdc_004`). The mux ``proc`` builds on
    ``SET`` to give the clear priority (``SET = rst_n ? ~set_n : 0``) is
    that encoding, not a choice between resets, and does not fire; a real
    mux on either pin does. One finding per flop.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    reset_domains = ctx.reset_domains
    recognised_syncs = ctx.reset_synchronizers

    violations: list[Violation] = []
    for f in ctx.flops:
        if f.cell.name in recognised_syncs:
            continue
        rd = reset_domains.get(f.cell.name)
        if rd is None:
            continue
        # A mux whose data legs are all constants is combinational logic
        # of its select — ``rst_n ? 1'b0 : 1'b1`` is an inverter — not a
        # choice between reset sources (rtl-buddy-cdc#354). A comb-driven
        # select is RDC-004's / RDC-005's to report, as it is once a
        # synthesis flow rewrites the mux into the ``$_NOT_`` it is.
        drv_cell = None
        for ctl in _comb_async_controls(rd):
            drv_cell = _live_mux_driver(module, ctl.bits[0], ctx.bit_drivers)
            if drv_cell is not None:
                break
        if drv_cell is None:
            continue
        # Walk only the mux's *data* legs for the message — the
        # select pin is a control signal, not a reset source, and
        # surfacing it as one is confusing. ``$mux`` has data pins
        # A / B and select S; ``$pmux`` has A (default) / B (cases)
        # / S (one-hot select); the gate-level muxes are in MUX_PINS.
        data_bits: list[Bit] = []
        for pin in MUX_PINS[drv_cell.type][0]:
            data_bits.extend(drv_cell.connections.get(pin, ()))
        fanin_ports = _backward_port_fanin(module, tuple(data_bits), ctx.bit_drivers)
        port_list = sorted(fanin_ports)
        if port_list:
            sources_phrase = (
                f"{len(port_list)} reset sources "
                f"({', '.join(port_list[:3])}"
                + ("..." if len(port_list) > 3 else "")
                + ")"
            )
        else:
            sources_phrase = "multiple reset sources"
        violations.append(
            Violation(
                rule_id="RDC-006",
                severity="warning",
                message=(
                    f"muxed async reset without local synchroniser: "
                    f"flop {f.cell.name}'s {_async_pin_phrase(rd, [ctl])} is driven by a "
                    f"{drv_cell.type} selecting between {sources_phrase}. "
                    f"The mux makes source selection explicit (why "
                    f"RDC-005 stays silent), but the selected reset's "
                    f"deassertion edge is still asynchronous to this "
                    f"flop's clock. Add a 2FF reset synchroniser in "
                    f"the consumer clock domain between the mux and "
                    f"this flop's reset pin."
                ),
                cell_name=f.cell.name,
            )
        )
    return violations


def _producer_async_reset_value(producer: Cell) -> str | None:
    """The bit a producer flop's ``Q`` takes when its async reset asserts.

    ``$adff`` / ``$adffe`` carry it in ``ARST_VALUE``; ``$dffsr`` /
    ``$dffsre`` reset through ``CLR``, which drives ``Q`` to 0. The
    gate-level forms (``$_DFF_XX1_``, ``$_DFFSR_*``) encode the same in
    the type name; :func:`flops.flop_reset` reads both. Every
    other producer (``$dff``, ``$sdff``, ``$aldff``, …) has no async
    reset value, so there is nothing to compare: ``None`` (#306).
    """
    rst = flop_reset(producer)
    if rst is None or rst.role not in ("arst", "clr"):
        return None
    return rst.value


def check_rdc_002(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-002 — Reset polarity mismatch.

    Two variants fire under this rule:

    *Flop→flop variant.* A flop's reset pin is driven *directly* (no
    inverter, no comb between) by another flop's ``Q``, and the
    consumer's polarity expectation doesn't match the producer's
    reset-value output. Concretely:

    * Let *P* be the producer flop and *C* the consumer flop.
    * When *P* enters reset, ``P.Q = P.ARST_VALUE``.
    * *C* enters reset when its reset pin equals ``C.ARST_POLARITY``.
    * If ``P.ARST_VALUE != C.ARST_POLARITY``, *C* does **not** enter
      reset when *P* does — a polarity wiring bug.
    * A resetless *P* (plain ``$dff``, ``$sdff``, …) has no reset
      value, so this variant skips it (#306).

    *Port-declared variant* (issue #107). When a top-level reset port
    carries a ``(* reset_polarity = "<low|high>" *)`` attribute, treat
    that declaration as authoritative. Any flop whose async reset
    traces back to that port (``ResetSource.source == "port"``) and
    whose inferred polarity disagrees with the declaration is reported.
    This catches the "designer added a ``posedge rst_n`` flop on a port
    the rest of the design treats as active-low" wiring bug — the
    structural fanin walk hides it because the connection is just a
    plain wire, but the user's declared intent gives us the reference
    to compare against.

    Both variants are suppressed when the consumer flop is a recognised
    reset-synchroniser stage (a polarity-inverting sync may be the
    deliberate fix, marked by ``(* reset_sync *)`` or matched by the
    constant-fed-head structural recogniser).

    This is a structural rule — it does not depend on the SDC clock
    declarations. It runs whether or not ``clock_spec`` is supplied.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    reset_domains = ctx.reset_domains
    recognised_syncs = ctx.reset_synchronizers
    polarity_overrides = ctx.reset_polarity_overrides

    # Group by (producer, producer_arst_value, consumer_polarity_bit)
    # so the typical "one upstream polarity wiring bug, N downstream
    # consumers" shape becomes one finding listing every affected
    # consumer — matches RDC-001's reset-tree grouping convention and
    # the fix-shape the user has to take.
    groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    # Port-declared variant uses a parallel grouping key: (port_name,
    # declared_polarity_bit, consumer_polarity_bit). Keeping the two
    # buckets separate avoids cross-contaminating their messages.
    port_groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    # Producers that are the register behind an abstracted block's
    # output pin (rtl-buddy-cdc#405).
    boundary_producers: set[str] = set()
    for f in ctx.flops:
        if f.cell.name in recognised_syncs:
            continue
        rd = reset_domains.get(f.cell.name)
        if rd is None or rd.reset is None:
            continue
        # Only fire on async-reset consumers (ARST). Sync-reset (SRST)
        # signals are intentional gating — e.g. a "kill" signal that
        # synchronously clears a pipeline — and the producer's own
        # ARST_VALUE has no semantic relationship with the consumer's
        # SRST_POLARITY. RDC-003 owns the sync-reset crossing concern;
        # RDC-002 stays scoped to the async-reset distribution tree
        # where the "consumer must enter reset when producer does"
        # invariant actually holds.
        if rd.reset.type != "async":
            continue
        consumer_polarity_bit = "1" if rd.reset.polarity == "high" else "0"
        if rd.reset.source == "inferred":
            producer_name = rd.reset.name
            producer = module.cells.get(producer_name)
            if producer is None:
                continue
            # If the producer is itself a recognised reset-synchroniser
            # stage, the user has vetted that the reset arrives cleanly —
            # any polarity inversion in the chain is intentional. Catches
            # the ``(* reset_sync *)``-marked-tail shape where the user
            # explicitly declared the chain trustworthy.
            if producer_name in recognised_syncs:
                continue
            producer_arst_value = _producer_async_reset_value(producer)
            if producer_arst_value is None:
                # Resetless producer (#306): no reset value of its own,
                # so no polarity to disagree with the consumer's.
                continue
            if producer_arst_value == consumer_polarity_bit:
                continue  # polarities match — wiring is correct
            groups[(producer_name, producer_arst_value, consumer_polarity_bit)].append(
                f.cell.name
            )
        elif rd.reset.source == "comb" and ctx.boundary_sources:
            # The reset pin wired straight to an abstracted block's
            # output: the greybox body names the register behind it.
            rst = flop_reset(f.cell)
            bits = rst.bits if rst is not None else ()
            src = ctx.boundary_sources.get(bits[0]) if len(bits) == 1 else None
            driver = src.driver if src is not None else None
            if src is None or driver is None or driver.reset_value is None:
                continue
            if driver.reset_value == consumer_polarity_bit:
                continue
            boundary_producers.add(src.label)
            groups[(src.label, driver.reset_value, consumer_polarity_bit)].append(
                f.cell.name
            )
        elif rd.reset.source == "port" and rd.reset.name in polarity_overrides:
            declared = polarity_overrides[rd.reset.name]
            declared_bit = "1" if declared == "high" else "0"
            if declared_bit == consumer_polarity_bit:
                continue
            port_groups[(rd.reset.name, declared_bit, consumer_polarity_bit)].append(
                f.cell.name
            )

    # A flop inside an abstracted block whose async reset is wired from
    # one of its pins, the pin driven straight from a register in the
    # parent (rtl-buddy-cdc#405).
    for fact, bit, _sources in _boundary_reset_arrivals(module, ctx, _ASYNC_LABELS):
        if fact.polarity is None or fact.reset_sync:
            continue
        drv = ctx.bit_drivers.get(bit)
        producer = module.cells.get(drv[0]) if drv is not None else None
        if drv is None or producer is None or drv[1] != "Q":
            continue
        if producer.name in recognised_syncs:
            continue
        value = _producer_async_reset_value(producer)
        if value is None or value == fact.polarity:
            continue
        groups[(producer.name, value, fact.polarity)].append(fact.flop)

    violations: list[Violation] = []
    for (producer_name, prod_val, cons_pol), consumers in groups.items():
        dsts = sorted(set(consumers))
        repr_cell = dsts[0]
        if len(dsts) == 1:
            dst_desc = f"destination flop: {dsts[0]}"
        else:
            dst_desc = (
                f"{len(dsts)} destination flops share this polarity "
                f"mismatch from the same source "
                f"(reset distribution tree): "
                f"{', '.join(dsts[:3])}" + (", ..." if len(dsts) > 3 else "")
            )
        violations.append(
            Violation(
                rule_id="RDC-002",
                severity="error",
                message=(
                    f"reset polarity mismatch: consumer flop(s) expect "
                    f"reset asserted on '{cons_pol}' "
                    f"(ARST_POLARITY={cons_pol}), but the producer "
                    f"{_producer_desc(producer_name, boundary_producers)} "
                    f"drives its reset to '{prod_val}' "
                    f"on assert (ARST_VALUE={prod_val}); consumer(s) "
                    f"will never enter reset when the producer does. Add "
                    f"an inverter between them, or flip the consumer's "
                    f"reset edge sensitivity to match. {dst_desc}"
                ),
                cell_name=repr_cell,
            )
        )
    for (port_name, decl_bit, cons_pol), consumers in port_groups.items():
        dsts = sorted(set(consumers))
        repr_cell = dsts[0]
        declared = "high" if decl_bit == "1" else "low"
        if len(dsts) == 1:
            dst_desc = f"destination flop: {dsts[0]}"
        else:
            dst_desc = (
                f"{len(dsts)} destination flops disagree with the "
                f"port-declared polarity: "
                f"{', '.join(dsts[:3])}" + (", ..." if len(dsts) > 3 else "")
            )
        violations.append(
            Violation(
                rule_id="RDC-002",
                severity="error",
                message=(
                    f"reset polarity mismatch with port-level declaration: "
                    f"port '{port_name}' is annotated "
                    f'(* reset_polarity = "{declared}" *) (active-{declared}, '
                    f"asserts on '{decl_bit}'), but the consumer flop(s) "
                    f"are wired active-{'high' if cons_pol == '1' else 'low'} "
                    f"(ARST_POLARITY={cons_pol}); the declared port "
                    f"polarity disagrees with the flop's reset edge "
                    f"sensitivity. Fix the flop's edge to match the port "
                    f"declaration, or remove the (* reset_polarity *) "
                    f"attribute if the declaration is wrong. {dst_desc}"
                ),
                cell_name=repr_cell,
            )
        )
    return violations


def _producer_desc(name: str, boundary: set[str]) -> str:
    """``flop x`` or ``register behind abstracted block output u.q``."""
    if name in boundary:
        return f"register behind abstracted block output {name}"
    return f"flop {name}"


def _trailing_bit(raw: str) -> str:
    """Yosys polarity / value parameters are binary strings. Return
    the trailing bit (``'1'`` or ``'0'``); empty string defaults to
    ``'0'`` — the conservative active-low / reset-value convention."""
    if not raw:
        return "0"
    return raw[-1] if raw[-1] in "01" else "0"


def check_rdc_007(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-007 — Reset-synchroniser chain with deassertion-polarity backwards.

    For every structurally-recognised reset-synchroniser chain (the
    canonical async-assert / sync-deassert 2FF idiom), checks that
    the chain head's ``D`` constant matches the *deassertion* value
    of the chain's reset polarity:

    * active-low reset (``ARST_POLARITY=0``) → head D must be ``1``
      so the chain's Q rises after the reset deasserts.
    * active-high reset (``ARST_POLARITY=1``) → head D must be ``0``.

    If the chain head loads the *asserted* value instead, the
    synchroniser is a one-shot: on the deassertion edge it reloads
    the asserted value and the chain's tail keeps driving the reset
    "asserted" forever. Worse, every downstream consumer using that
    chain's output as their ``ARST`` is silently exempted from
    RDC-001..-006 because the analyzer treats the chain as a valid
    synchroniser.

    Severity ``error`` — a chain that never deasserts is a hard
    functional bug; downstream consumers stay held in reset
    permanently.

    Limitations (documented; do not extend RDC-007 to cover):

    * User-marked ``(* reset_sync *)`` flops whose chain head isn't
      constant-fed are not checkable structurally — the structural
      recogniser has no head D-constant to compare against.
    * Sync-reset (``SRST``) chains are out of scope; RDC-007 stays
      scoped to the async-assert / sync-deassert async-reset idiom.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []
    for chain in ctx.reset_sync_chains:
        head_d = _trailing_bit(chain.head_d_constant)
        # Deassertion bit is the inverse of the assertion polarity.
        deassert_bit = "0" if chain.polarity == "high" else "1"
        if head_d == deassert_bit:
            continue
        tail = chain.flops[0]
        head = chain.flops[-1]
        polarity_word = "active-high" if chain.polarity == "high" else "active-low"
        violations.append(
            Violation(
                rule_id="RDC-007",
                severity="error",
                message=(
                    f"reset-synchroniser chain {tail} ← ... ← {head} has its "
                    f"head D tied to '{head_d}', but the chain's reset is "
                    f"{polarity_word} (deasserts on '{deassert_bit}'). The "
                    f"chain reloads the *asserted* value on the deassertion "
                    f"edge — its output is a one-shot stuck driving the "
                    f"asserted value forever, and every downstream consumer "
                    f"using {tail}.Q as their ARST will never leave reset. "
                    f"Tie the head's D to 1'b{deassert_bit} — the deasserted "
                    f"value for an {polarity_word} reset."
                ),
                cell_name=tail,
            )
        )
    return violations


def _port_typed_to_clock(
    port_name: str,
    clock: str,
    clock_spec: ClockSpec | None,
    typing: PortTyping | None = None,
    bits: set[Bit] | None = None,
) -> bool:
    """``port_name`` carries ``set_input_delay -clock C`` with ``C`` on
    ``clock``'s root (the same comparison CDC-006 makes for a typed
    port): the port is launched synchronously to ``clock``. An
    unconstrained-sentinel port is not typed.

    On a port typed bit by bit (rtl-buddy-cdc#394, ``typing``) every bit
    in ``bits`` — the port bits actually used, or the whole port when
    none of them is known — must carry such a clock."""
    if clock_spec is None:
        return False
    if typing is not None and typing.is_per_bit(port_name):
        port = typing.module.ports[port_name]
        positions = [i for i, b in enumerate(port.bits) if bits and b in bits]
        clocks = {
            typing.clock_of_bit(port_name, i)
            for i in (positions or range(len(port.bits)))
        }
        return all(
            c is not None
            and c != UNCONSTRAINED_SENTINEL
            and clock_spec.resolve(c) == clock_spec.resolve(clock)
            for c in clocks
        )
    port_clk = clock_spec.port_clock.get(port_name)
    if port_clk is None or port_clk == UNCONSTRAINED_SENTINEL:
        return False
    return clock_spec.resolve(port_clk) == clock_spec.resolve(clock)


def check_rdc_008(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """RDC-008 — Unsynced primary-reset-port deassertion.

    Fires when a flop's async reset is driven *directly* by a top-level
    input port (``ResetDomain.reset.source == "port"``) and the flop
    is not itself part of a recognised reset-synchroniser chain. RDC-001
    is the symmetric rule for foreign-domain flop-sourced resets
    (``source == "inferred"``); RDC-008 fills the port-source gap.

    Reset assertion is fine (combinational propagation from the port),
    but the deassertion edge is unsynchronised to the consumer clock —
    recovery/removal timing violations can leave random subsets of
    flops in different reset states. Textbook fix: a 2FF reset-
    synchroniser chain in the consumer clock domain whose ``ARST`` is
    the raw port; downstream consumers then use the chain's tail Q.

    Severity ``error`` — methodology bug; the chain's absence is the
    root cause of a class of intermittent silicon issues.

    Detection groups by ``(port_name, consumer_clock)``: one finding
    per port per clock domain listing every affected consumer flop.

    **Asymmetric detection.** RDC-008 only fires when the user has
    clearly *built* reset-sync infrastructure for the port somewhere:
    that signals intent (the user knows the port needs
    synchronisation), and a flop that still takes the raw port is a
    methodology bug rather than a simplification. Two shapes fire, and
    the message says which (rtl-buddy-cdc#398):

    * the consumers' clock domain has **no chain** for the port — the
      chain was built in another domain and missed in this one; the fix
      is a chain here;
    * the consumers' clock domain **has a chain** for the port and these
      flops bypass it, taking the raw port where they should take the
      chain's output; the message names the chain's tail, the reset
      they should use.

    Designs that use the raw reset port directly in every consumer
    domain, with no synchroniser for it anywhere (the common pattern in
    small unit-test RTL), stay silent — they're a different concern,
    not what RDC-008 is calibrated for.

    Suppression:

    * Consumer flop is in :func:`find_reset_synchronizers` set — the
      chain's *own* flops have their ARST as the port by design (that's
      the chain's input). They're recognised members, so they don't
      fire.
    * Consumer flop is marked ``(* reset_sync *)`` (user-vouched).
    * Reset source is ``"inferred"`` (RDC-001), ``"comb"`` (RDC-004),
      or ``"constant"`` (no failure mode). RDC-008 stays narrowly on
      ``"port"``.
    * Sync-reset (``SRST``) consumers are skipped — RDC-008 is scoped
      to async-reset distribution only.
    * Port has no sync chain anywhere in the design (the
      "every-consumer-uses-the-raw-port" simplification).
    * The SDC types the port to the consumers' clock
      (``set_input_delay -clock <clk> [get_ports rst_n]``, compared on
      the clock root): the integrator guarantees the reset is already
      synchronous to that clock (rtl-buddy-cdc#378). A port typed to
      another clock still fires for this one.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    reset_domains = ctx.reset_domains
    recognised_syncs = ctx.reset_synchronizers

    # First pass: collect every unsynced port-sourced ARST consumer,
    # grouped by (port, consumer_clock).
    unsynced_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    # The reset-port bits each group's consumers use: a bus port typed bit
    # by bit is judged on those bits (rtl-buddy-cdc#394).
    group_bits: dict[tuple[str, str], set[Bit]] = defaultdict(set)
    for f in ctx.flops:
        if f.cell.name in recognised_syncs:
            continue
        rd = reset_domains.get(f.cell.name)
        if rd is None or rd.reset is None:
            continue
        if rd.reset.type != "async" or rd.reset.source != "port":
            continue
        consumer_clk = ctx.domains.get(f.cell.name)
        if consumer_clk is None:
            continue
        unsynced_groups[(rd.reset.name, consumer_clk)].append(f.cell.name)
        if rd.controls:
            group_bits[(rd.reset.name, consumer_clk)].update(rd.controls[0].bits)
    typing = _port_typing(ctx, module, clock_spec) if clock_spec is not None else None

    # Per-port: which clock domains DO have a recognised reset-sync
    # chain consuming this port? Determined by walking recognised sync
    # flops and consulting their reset source. A chain's own flops have
    # rd.reset.source == "port" with rd.reset.name == the port driving
    # them; their domain is the sync chain's clock domain.
    synced_clocks_by_port: dict[str, set[str]] = defaultdict(set)
    for sync_name in recognised_syncs:
        rd = reset_domains.get(sync_name)
        if rd is None or rd.reset is None:
            continue
        if rd.reset.source != "port":
            continue
        sync_clk = ctx.domains.get(sync_name)
        if sync_clk is None:
            continue
        synced_clocks_by_port[rd.reset.name].add(sync_clk)

    # Per (port, clock): the reset each chain hands its consumers — the
    # chain's tail — for the message of a group that bypasses a chain in
    # its own domain. Built on first use: most designs never get here.
    sync_outputs: dict[tuple[str, str], tuple[list[str], bool]] | None = None

    violations: list[Violation] = []
    for (port_name, consumer_clk), consumers in sorted(unsynced_groups.items()):
        # The asymmetric-intent gate: only fire when the user has built
        # a chain for this port in *some* domain. Without that signal
        # the design likely just uses the raw port as-is in every
        # domain (a simplification we don't flag here).
        synced_clocks = synced_clocks_by_port[port_name]
        if not synced_clocks:
            continue
        # ``set_input_delay -clock C`` on the reset port says the
        # integrator times it against ``C``: its deassertion is already
        # synchronous to consumers clocked by ``C`` (rtl-buddy-cdc#378).
        if _port_typed_to_clock(
            port_name,
            consumer_clk,
            clock_spec,
            typing,
            group_bits.get((port_name, consumer_clk)),
        ):
            continue
        consumer_names = sorted(set(consumers))
        # Single-flop shortcut: one unsynced consumer in a domain that
        # otherwise has no need for a sync chain often reflects a
        # designer judgement call (the lone flop's startup timing
        # happens to align). RDC-008 stays narrowly on the clearer
        # methodology bug: ≥2 unsynced consumers in the same (port,
        # clk) group, indicating the user has built a distribution
        # pattern that's missing the sync stage.
        if len(consumer_names) < 2:
            continue
        consumer_desc = (
            f"{len(consumer_names)} flops ({', '.join(consumer_names[:3])}"
            + ("..." if len(consumer_names) > 3 else "")
            + ")"
        )
        clk_phrase = (
            f"in {consumer_clk}" if consumer_clk else "in an untraceable clock domain"
        )
        hazard = (
            "Reset assertion is fine, but the deassertion edge is "
            "unsynchronised to the consumer clock — recovery/removal timing "
            "violations can leave random subsets of flops in different "
            "reset states."
        )
        if consumer_clk in synced_clocks:
            # A chain for this port exists in this very domain: these
            # flops bypass it (rtl-buddy-cdc#398).
            if sync_outputs is None:
                sync_outputs = _reset_sync_outputs(ctx, recognised_syncs)
            outs, structural = sync_outputs.get((port_name, consumer_clk), ([], False))
            out_desc = ", ".join(f"'{o}'" for o in outs[:3]) + (
                ", ..." if len(outs) > 3 else ""
            )
            if structural:
                sync_desc = f"reset-synchroniser chain (tail {out_desc})"
                fix = f"Reset these flops from the chain's tail {out_desc}"
            else:
                sync_desc = f"reset synchroniser (stages {out_desc})"
                fix = "Reset these flops from the synchroniser's output"
            message = (
                f"unsynced primary-reset port: top-level reset port "
                f"'{port_name}' drives {consumer_desc} {clk_phrase} "
                f"directly, bypassing the {sync_desc} that {consumer_clk} "
                f"already has for '{port_name}'. {hazard} {fix} instead "
                f"of the raw port."
            )
        else:
            elsewhere = ", ".join(sorted(synced_clocks))
            message = (
                f"unsynced primary-reset port: top-level reset port "
                f"'{port_name}' drives {consumer_desc} {clk_phrase} "
                f"directly, with no reset-synchroniser chain in that clock "
                f"domain (there is one for it in {elsewhere}). {hazard} "
                f"Add a 2FF reset-synchroniser chain in "
                f"{consumer_clk or 'the consumer clock domain'} whose "
                f"ARST is '{port_name}', and route consumers through "
                f"the chain's tail."
            )
        violations.append(
            Violation(
                rule_id="RDC-008",
                severity="error",
                message=message,
                cell_name=consumer_names[0],
            )
        )
    return violations


def _reset_sync_outputs(
    ctx: _RuleContext, recognised_syncs: frozenset[str]
) -> dict[tuple[str, str], tuple[list[str], bool]]:
    """Per ``(reset port, clock)``: the flops whose ``Q`` is the
    synchronised reset of that port in that clock — each structural
    chain's tail (:func:`~rtl_buddy_cdc.reset_domain.iter_reset_sync_chains`)
    — for RDC-008's message (rtl-buddy-cdc#398), with ``True``. A
    ``(port, clock)`` whose recognised synchroniser flops form no
    structural chain (user-marked ``(* reset_sync *)`` stages fed from
    logic) lists those flops instead, with ``False``: which of them is
    the output is not recoverable."""
    out: dict[tuple[str, str], list[str]] = defaultdict(list)

    def _key(name: str) -> tuple[str, str] | None:
        rd = ctx.reset_domains.get(name)
        clk = ctx.domains.get(name)
        if rd is None or rd.reset is None or rd.reset.source != "port" or not clk:
            return None
        return (rd.reset.name, clk)

    for chain in ctx.reset_sync_chains:
        key = _key(chain.flops[0])
        if key is not None:
            out[key].append(chain.flops[0])
    marked: dict[tuple[str, str], list[str]] = defaultdict(list)
    for name in recognised_syncs:
        key = _key(name)
        if key is not None and key not in out:
            marked[key].append(name)
    result = {k: (sorted(v), True) for k, v in out.items()}
    result.update({k: (sorted(v), False) for k, v in marked.items()})
    return result


def check_cdc_011(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-011 — Unconstrained primary input captured by clocked logic.

    Fires on top-level input ports that the SDC didn't type via
    ``set_input_delay -clock <name>`` but that physically reach a
    flop's ``D`` pin — or its enable or synchronous-reset (``SRST``)
    pin. ``sdc.synthesize_unconstrained_inputs`` assigns
    :data:`UNCONSTRAINED_SENTINEL` as ``port_clock`` for any such port;
    :func:`find_crossings` then walks them and emits port-sourced
    crossings whose ``src_clock`` carries the sentinel. The walk ends on
    ``SRST`` as on ``D`` since rtl-buddy-cdc#375, so the separate
    ``SRST``-pin walk issue rtl-buddy-cdc#272 needed is gone
    (rtl-buddy-cdc#383). Destinations are merged per port before
    severity is decided, so a port captured on a ``D`` pin in one domain
    and an ``SRST`` pin in another still collapses to one finding.

    Severity escalation by shape:

    * **error** when one port lands on flops in ``>=2`` distinct
      destination clock domains. A single port cannot be synchronous
      to two clocks at once, so this is intrinsically wrong
      regardless of SDC opinion — typing it on either side won't
      silence the rule, only fixing the RTL (or adding a synchronizer
      on the foreign side) will.
    * **warning** when the port lands in a single destination domain.
      The usual fix is adding ``set_input_delay -clock <name>`` to
      assert which domain the port belongs to (and adding a 2FF
      synchronizer if it's a different domain than declared). This is
      a methodology gap, not a hard bug.

    One :class:`Violation` per source port — the message lists every
    distinct destination clock, so a port fanning out across many
    flops in two domains collapses to a single error rather than a
    fixture-per-flop flood.
    """
    # {port: {(dst_clock, dst_flop_cell_name), ...}}: every capture the
    # crossing walk found (D, EN and SRST pins alike), deduplicated.
    by_port: dict[str, set[tuple[str, str]]] = defaultdict(set)
    # A port typed bit by bit (rtl-buddy-cdc#394) is reported by its
    # untyped bits only: ``d[3]``, not ``d``.
    labels: dict[str, str] = {}
    for c in crossings:
        if c.src_port is None:
            continue
        if c.src_clock != UNCONSTRAINED_SENTINEL:
            continue
        by_port[c.src_port].add((c.dst_clock, c.dst_flop.cell.name))
        labels.setdefault(c.src_port, c.src_port_label or c.src_port)

    violations: list[Violation] = []
    for port_name in sorted(by_port):
        dsts = by_port[port_name]
        port = labels[port_name]
        dst_clocks = sorted({clk for clk, _cell in dsts})
        # Representative cell for source-location reporting: pick the
        # alphabetically-first destination flop so the reporter has
        # something concrete to anchor on.
        repr_cell = sorted(cell for _clk, cell in dsts)[0]
        if len(dst_clocks) > 1:
            violations.append(
                Violation(
                    rule_id="CDC-011",
                    severity="error",
                    message=(
                        f"unconstrained primary input {port!r} is "
                        f"captured in multiple clock domains "
                        f"({dst_clocks}); a single port cannot be "
                        f"synchronous to more than one clock — type it with "
                        f"its true source clock, e.g. `set_input_delay "
                        f"-clock {_tcl_word(dst_clocks[0])} {SDC_HINT_DELAY} "
                        f"[get_ports {_sdc_port_word(port)}]` (the clock "
                        f"must be the port's real source clock and the "
                        f"{SDC_HINT_DELAY} delay is a placeholder for its "
                        f"real external input delay), and add a "
                        f"synchronizer on at least one destination"
                    ),
                    cell_name=repr_cell,
                )
            )
        else:
            (dst_clk,) = dst_clocks
            violations.append(
                Violation(
                    rule_id="CDC-011",
                    severity="warning",
                    message=(
                        f"unconstrained primary input {port!r} has no "
                        f"set_input_delay -clock typing in the SDC "
                        f"but is captured in domain {dst_clk!r}; add "
                        f"`set_input_delay -clock {_tcl_word(dst_clk)} "
                        f"{SDC_HINT_DELAY} [get_ports {_sdc_port_word(port)}]` "
                        f"(the {SDC_HINT_DELAY} delay is a placeholder: set "
                        f"the port's real external input delay), or declare "
                        f"the port's true source clock and add a synchronizer"
                    ),
                    cell_name=repr_cell,
                )
            )
    return violations


# Cummings's rule of thumb: the src pulse must be ≥ PULSE_FACTOR × dst
# period for the dst flop to reliably capture it. 1.5× absorbs a
# typical dst-clock phase + metastability resolution budget. Hard-coded
# for v1 — a CLI flag is deferred (see #47 §7).
PULSE_FACTOR = 1.5


def check_cdc_009(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-009: pulse-width risk on fast-to-slow data crossings.

    Fires when a single-bit, flop-sourced crossing has:
    - both clocks declared with periods in the SDC,
    - ``src_period * PULSE_FACTOR < dst_period`` (src enough faster
      that a 1-cycle pulse may slip between dst rising edges), and
    - the src flop's D pin matches the edge-detector pattern
      ``A & ~A_d`` (per :func:`rtl_buddy_cdc.pulse.classify_d_pin_shape`).

    Severity is ``warning`` — single-bit pulse loss is a methodology
    smell, not unconditional breakage. Pairs with CDC-001/002 (missing
    sync). See issue #47 for the full design.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    if clock_spec is None:
        return []

    out: list[Violation] = []
    for c in crossings:
        if c.src_clock == UNCONSTRAINED_SENTINEL:
            continue
        if c.width != 1:
            continue
        # A pulse register behind an abstracted block's output pin: the
        # greybox body classified it (rtl-buddy-cdc#405).
        bsrc = _boundary_source_of(c, ctx) if c.src_flop is None else None
        if c.src_flop is None and (
            bsrc is None or bsrc.driver is None or not bsrc.driver.pulse
        ):
            continue
        src_clk = clock_spec.clocks.get(c.src_clock)
        dst_clk = clock_spec.clocks.get(c.dst_clock)
        if src_clk is None or dst_clk is None:
            continue
        if src_clk.period * PULSE_FACTOR >= dst_clk.period:
            continue
        if c.src_flop is not None:
            d_bits = c.src_flop.cell.connections.get("D", ())
            if len(d_bits) != 1:
                continue
            shape = classify_d_pin_shape(
                d_bits[0], c.src_clock, module, ctx.bit_drivers, ctx.domains
            )
            if shape != "pulse":
                continue
        out.append(
            Violation(
                rule_id="CDC-009",
                severity="warning",
                message=(
                    f"pulse-width risk on "
                    f"{c.src_flop.name if c.src_flop is not None else c.src_name!r} → "
                    f"{c.dst_flop.name!r}: src clock {c.src_clock!r} "
                    f"(period {src_clk.period}) is faster than dst "
                    f"clock {c.dst_clock!r} (period {dst_clk.period}); "
                    f"a 1-cycle src pulse may not be captured. "
                    f"Consider a pulse-stretcher, toggle synchronizer, "
                    f"or req/ack handshake."
                ),
                crossing=c,
                cell_name=(
                    c.src_flop.cell.name
                    if c.src_flop is not None
                    else c.src_boundary[0]
                    if c.src_boundary is not None
                    else None
                ),
            )
        )
    return out


def _has_xor_tail_pulse_recovery(
    head: Flop,
    head_clock: str,
    ctx: _RuleContext,
    module: Module,
) -> bool:
    """True iff the dst-side chain starting at ``head`` ends in the
    canonical pulse-sync XOR-tail shape.

    The canonical pulse-synchroniser idiom that closes the
    fast-to-slow toggle event-loss class:

        toggle_q (src_clk) → sync_meta (dst_clk) → sync_q (dst_clk)
                                                       │
                                            ┌──────────┴──────────┐
                                            ▼                     ▼
                                        sync_q_d              ┌───XOR───┐ → pulse_out
                                        (dst_clk)             │  inputs:│
                                            │                 │  sync_q,│
                                            └─────────────────► sync_q_d
                                                              └─────────┘

    Walks the dst-domain chain from ``head``. Confirms the chain
    tail's Q is consumed by:

    1. A follow-on flop in the same dst_clock domain whose ``D``
       is exactly tail.Q (the ``sync_q_d`` of the diagram), directly or
       through that flop's own synchronous-reset ``$mux``
       (:func:`_own_srst_data_leg`, rtl-buddy-cdc#376).
    2. An XOR cell (``$xor`` / ``$_XOR_``) whose two inputs are
       tail.Q and that follow-on flop's Q.

    Returns ``True`` if both are present. The follow-on flop's Q
    fanout beyond the XOR is irrelevant — it can drive any number
    of consumers.

    Used by CDC-013 as a positive-recognition suppression: a chain
    whose toggle source is matched by an XOR-tail destination is
    the correct fast-to-slow idiom, not the bug CDC-013 was
    designed to flag.
    """
    chain = _sync_chain_flops(
        module,
        head,
        head_clock,
        ctx.domains,
        ctx.reader_counts,
        d_bit_to_single_bit_flop=ctx.d_bit_to_single_bit_flop,
        srst_mux_data_bit_to_single_bit_flop=ctx.srst_mux_data_bit_to_single_bit_flop,
    )
    if len(chain) < 2:
        # The XOR-tail breaks _sync_chain_depth's exactly-one-reader
        # invariant on the chain tail, so the chain returned here is
        # the prefix up to (but not including) the tail. Pick the
        # last flop in this prefix as the chain head's downstream
        # 1-stage neighbour and look for the tail flop manually
        # downstream.
        return False
    tail = chain[-1]
    if len(tail.q) != 1:
        return False
    tail_q = tail.q[0]
    if not isinstance(tail_q, int):
        return False

    follow_flop_q: int | None = None
    xor_cells: list[Cell] = []
    for cell in module.cells.values():
        ctype = cell.type
        is_xor = ctype in {"$xor", "$_XOR_"}
        is_flop = is_ff_cell(ctype)
        if not is_xor and not is_flop:
            continue
        for port_name, bits in cell.connections.items():
            if port_name in _OUTPUT_PINS or port_name in {"CLK", "C"}:
                continue
            if any(b == tail_q for b in bits if isinstance(b, int)):
                if is_xor:
                    xor_cells.append(cell)
                elif is_flop and port_name == "D":
                    # Candidate sync_q_d. Must be a 1-bit follow-on
                    # in the same dst_clock domain.
                    if ctx.domains.get(cell.name) != head_clock:
                        continue
                    q_bits = cell.connections.get("Q", ())
                    d_bits = cell.connections.get("D", ())
                    if len(q_bits) != 1 or len(d_bits) != 1:
                        continue
                    if not isinstance(q_bits[0], int):
                        continue
                    # Reject if D is wider than 1 bit or if the
                    # follow-on flop is multi-driver.
                    follow_flop_q = q_bits[0]
                break

    if follow_flop_q is None:
        # The delayed copy may read the tail through its own synchronous-
        # reset ``$mux`` (rtl-buddy-cdc#376): ``proc`` leaves the reset
        # in front of ``D``, ``opt_dff`` folds it into an ``$sdff``.
        behind = ctx.srst_mux_data_bit_to_single_bit_flop.get(tail_q)
        if (
            behind is not None
            and len(behind.q) == 1
            and isinstance(behind.q[0], int)
            and ctx.domains.get(behind.cell.name) == head_clock
            and _own_srst_data_leg(
                module,
                behind,
                head_clock,
                ctx.domains,
                ctx.bit_drivers,
                ctx.reader_counts,
            )
            == (tail_q,)
        ):
            follow_flop_q = behind.q[0]

    if follow_flop_q is None or not xor_cells:
        return False

    # Confirm at least one XOR cell has both tail_q and follow_q as inputs.
    for xor in xor_cells:
        inputs: set[int] = set()
        for port_name, bits in xor.connections.items():
            if port_name in _OUTPUT_PINS:
                continue
            for b in bits:
                if isinstance(b, int):
                    inputs.add(b)
        if tail_q in inputs and follow_flop_q in inputs:
            return True

    return False


def check_cdc_013(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-013 — Fast-to-slow control-event loss on a toggle synchroniser.

    A toggle synchroniser ( ``always_ff @(posedge src_clk) if (en)
    src_q <= ~src_q;`` ) is the textbook fix for CDC-009's pulse-
    width problem when consecutive events are guaranteed to be far
    enough apart at the application level. The destination
    typically synchronises ``src_q`` through a 2FF chain and runs an
    XOR edge detector ``toggle_sync ^ toggle_sync_d`` to recover one
    pulse per event.

    The pattern is *structurally* safe for metastability — the 2FF
    sync handles that — but it does not guarantee event accounting.
    If two events occur close enough together that ``src_q`` toggles
    twice between two destination samples, the destination observes
    zero edges and both events are silently lost. CDC-013 flags the
    pattern for review.

    Fires when:

    - Both clocks declared with periods in the SDC.
    - ``src_period * PULSE_FACTOR < dst_period`` (parallel to
      CDC-009's threshold).
    - The src flop's ``D`` pin matches the toggle pattern
      ``D = en ? ~Q : Q`` per
      :func:`rtl_buddy_cdc.pulse.classify_toggle_d_pin` — through a
      hold ``$mux``, or folded into an enable flop as ``D = ~Q`` with
      ``en`` on the enable pin (what ``opt_dff`` produces,
      rtl-buddy-cdc#338).

    Severity ``warning`` — many designs use this pattern correctly
    by rate-limiting events at the application level (or by
    guaranteeing one-in-flight via downstream backpressure). The
    rule invites review rather than declaring an unambiguous bug.
    Handshake / counter-with-backpressure patterns naturally fall
    outside the classifier (their ``D`` is a priority-encoded mux
    nest or an adder, not the ``Q``/``~Q`` mux shape) and stay
    silent.

    Complement to CDC-009 — both flag fast-to-slow data-loss
    classes but on different ``D``-pin shapes; CDC-009 owns the
    raw-pulse case, CDC-013 owns the toggle case.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    if clock_spec is None:
        return []

    out: list[Violation] = []
    for c in crossings:
        if c.src_clock == UNCONSTRAINED_SENTINEL:
            continue
        if c.width != 1:
            continue
        # A toggle register behind an abstracted block's output pin: the
        # greybox body classified it (rtl-buddy-cdc#405).
        bsrc = _boundary_source_of(c, ctx) if c.src_flop is None else None
        if c.src_flop is None and (
            bsrc is None or bsrc.driver is None or not bsrc.driver.toggle
        ):
            continue
        src_clk = clock_spec.clocks.get(c.src_clock)
        dst_clk = clock_spec.clocks.get(c.dst_clock)
        if src_clk is None or dst_clk is None:
            continue
        if src_clk.period * PULSE_FACTOR >= dst_clk.period:
            continue
        if c.src_flop is not None:
            d_bits = c.src_flop.cell.connections.get("D", ())
            q_bits = c.src_flop.cell.connections.get("Q", ())
            if len(d_bits) != 1 or len(q_bits) != 1:
                continue
            if c.src_flop.cell.name in ctx.user_handshakes:
                continue  # (* cdc_handshake *) — req toggle is backpressured until ack (#247)
            # A synchronous reset on the toggle flop is part of the flop:
            # classify what it samples between resets (rtl-buddy-cdc#376),
            # as on the ``$sdffe`` that ``opt_dff`` folds it into.
            src_leg = _own_srst_data_leg(
                module,
                c.src_flop,
                c.src_clock,
                ctx.domains,
                ctx.bit_drivers,
                ctx.reader_counts,
            )
            shape = classify_toggle_d_pin(
                src_leg[0] if src_leg is not None else d_bits[0],
                q_bits[0],
                module,
                ctx.bit_drivers,
                flop=c.src_flop.cell,
            )
            if shape != "toggle":
                continue
        # Suppress on the canonical pulse-synchroniser shape
        # (toggle + 2FF + XOR tail in dst domain) — that's the
        # *correct* idiom, not the bug CDC-013 targets. See
        # _has_xor_tail_pulse_recovery for the structural match.
        if _has_xor_tail_pulse_recovery(c.dst_flop, c.dst_clock, ctx, module):
            continue
        out.append(
            Violation(
                rule_id="CDC-013",
                severity="warning",
                message=(
                    f"toggle-synchroniser event-loss risk on "
                    f"{c.src_flop.name if c.src_flop is not None else c.src_name!r}"
                    f" → {c.dst_flop.name!r}: src "
                    f"clock {c.src_clock!r} (period {src_clk.period}) "
                    f"is faster than dst clock {c.dst_clock!r} (period "
                    f"{dst_clk.period}); the src flop toggles on an "
                    f"enable (D = en ? ~Q : Q) and two events between "
                    f"dst samples cancel to zero edges at the destination. "
                    f"Use a req/ack handshake (source holds value until "
                    f"ack returns) or an event counter with backpressure "
                    f"to prevent a second event before the first is "
                    f"observed."
                ),
                crossing=c,
                cell_name=(
                    c.src_flop.cell.name
                    if c.src_flop is not None
                    else c.src_boundary[0]
                    if c.src_boundary is not None
                    else None
                ),
            )
        )
    return out


def _flop_functional_fanin_bits(flop: Flop) -> tuple[Bit, ...]:
    """The input bits a flop's next *value* flows through: ``D``, the
    clock enable and a synchronous reset — not an asynchronous reset,
    set or load (rtl-buddy-cdc#359).

    The acknowledge walk in :func:`_has_dst_to_src_feedback` follows
    these pins only, so a register that hears the destination solely
    through a shared reset carries no acknowledge.
    """
    cell = flop.cell
    pins = ["D"]
    en = flop_enable_pin(cell)
    if en is not None:
        pins.append(en)
    rst = flop_reset(cell)
    if rst is not None and rst.kind == "sync":
        pins.append(rst.pin)
    out: list[Bit] = []
    for pin in pins:
        out.extend(b for b in cell.connections.get(pin, ()) if isinstance(b, int))
    return tuple(out)


def _hold_control_bits(
    flop: Flop,
    module: Module,
    bit_drivers: dict[Bit, tuple[str, str, int]],
    *,
    max_depth: int = 8,
) -> tuple[Bit, ...]:
    """The bits that decide whether ``flop`` loads or holds
    (rtl-buddy-cdc#369): its clock enable, plus the selects of its
    *hold muxes* — the muxes on a mux-data-leg path from ``D`` back to
    the flop's own ``Q`` (``if (load) q <= x;`` lowers to
    ``$mux(A=q, B=x, S=load)``).

    A mux whose legs never lead back to ``Q`` computes the loaded
    *value* (``q <= m ? ~x : x``) and contributes nothing: its select
    changes what is stored, not when. Walked through mux data legs only,
    at most ``max_depth`` muxes deep.
    """
    cell = flop.cell
    out: list[Bit] = []
    en = flop_enable_pin(cell)
    if en is not None:
        out.extend(b for b in cell.connections.get(en, ()) if isinstance(b, int))
    q_bits = {b for b in flop.q if isinstance(b, int)}
    # The mux tree behind D, through data legs only.
    tree: dict[str, tuple[tuple[Bit, ...], tuple[Bit, ...]]] = {}
    frontier: list[Bit] = [b for b in flop.d if isinstance(b, int)]
    for _ in range(max_depth):
        nxt: list[Bit] = []
        for b in frontier:
            drv = bit_drivers.get(b)
            if drv is None or drv[0] in tree:
                continue
            mux = module.cells[drv[0]]
            pins = MUX_PINS.get(mux.type)
            if pins is None:
                continue
            data = tuple(
                d
                for p in pins[0]
                for d in mux.connections.get(p, ())
                if isinstance(d, int)
            )
            sel = tuple(
                s
                for p in pins[1]
                for s in mux.connections.get(p, ())
                if isinstance(s, int)
            )
            tree[mux.name] = (data, sel)
            nxt.extend(data)
        if not nxt:
            break
        frontier = nxt
    # A mux holds when one of its data legs is Q or another holding mux.
    holds: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, (legs, _sel) in tree.items():
            if name in holds:
                continue
            for d in legs:
                drv = bit_drivers.get(d)
                if d in q_bits or (drv is not None and drv[0] in holds):
                    holds.add(name)
                    changed = True
                    break
    for name in sorted(holds):
        out.extend(tree[name][1])
    return tuple(out)


def _has_dst_to_src_feedback(
    module: Module,
    crossing: Crossing,
    domains: dict[str, str | None],
    bit_drivers: dict[Bit, tuple[str, str, int]],
    flops_by_name: dict[str, Flop],
    *,
    max_flop_hops: int = 6,
    max_relay_hops: int = 6,
    excluded: frozenset[str] = frozenset(),
    fanin_cache: dict[str, set[str]] | None = None,
    boundary_sources: Mapping[Bit, BoundarySource] | None = None,
) -> bool:
    """Does *this crossing's* payload wait for an acknowledge from the
    destination?

    ``boundary_sources`` (rtl-buddy-cdc#408): an abstracted block's
    output pin the walk reaches launches in its clock, so a pin in the
    destination clock is an acknowledge — the register behind it would
    be one flat.

    **The acknowledge path** (rtl-buddy-cdc#359, #369): a chain of
    registers from a ``dst_clock`` register to the payload register's
    **load / hold control** — :func:`_hold_control_bits`: its clock
    enable, or the select of the mux that holds it. Walked backward:

    1. from the payload register (``crossing.src_flop``), only its hold
       control's combinational fanin — never its ``D`` value: a
       destination signal that only changes *what* is loaded (a mode bit
       steering ``q <= m ? ~x : x``) does not hold anything;
    2. then register to register through
       :func:`_flop_functional_fanin_bits` (``D`` / enable / synchronous
       reset — not an asynchronous reset, so a shared reset is no
       acknowledge), at most ``max_flop_hops`` registers of
       ``src_clock`` (the ack synchroniser, the request / busy flops the
       load condition reads — the request generator's own control is
       reached this way when the load is derived from it);
    3. then, if needed, through registers of *other* domains — an ack
       relayed destination → third domain → source — at most
       ``max_relay_hops`` of them. Whether each relay hop is synchronised
       is CDC-001's question.

    The walk reports feedback on reaching a ``dst_clock`` register.
    ``excluded`` registers (clock dividers, reset synchronisers; see
    :func:`_ack_walk_excluded`) are never traversed or accepted.

    Feedback presence is a **crossing-level** property: scoping the walk
    to ``crossing.src_flop`` stops an unrelated handshake between the
    same domain pair from silencing a broken crossing (rtl-buddy-cdc#239).

    ``fanin_cache`` maps a register name to the registers in its
    functional fanin; it depends only on the register, so a caller
    checking many crossings shares one dict.
    """
    src_flop = crossing.src_flop
    if src_flop is None:
        return False
    control = _hold_control_bits(src_flop, module, bit_drivers)
    if not control:
        return False
    return (
        crossing.dst_clock
        in _ack_walk(
            module,
            control,
            crossing.src_clock,
            domains,
            bit_drivers,
            flops_by_name,
            stop_at=crossing.dst_clock,
            seen={src_flop.cell.name},
            max_flop_hops=max_flop_hops,
            max_relay_hops=max_relay_hops,
            excluded=excluded,
            fanin_cache=fanin_cache,
            boundary_sources=boundary_sources,
        )[0]
    )


def _ack_walk(
    module: Module,
    control: tuple[Bit, ...],
    src_clock: str | None,
    domains: dict[str, str | None],
    bit_drivers: dict[Bit, tuple[str, str, int]],
    flops_by_name: dict[str, Flop],
    *,
    stop_at: str | None = None,
    seen: set[str] | None = None,
    max_flop_hops: int = 6,
    max_relay_hops: int = 6,
    excluded: frozenset[str] = frozenset(),
    fanin_cache: dict[str, set[str]] | None = None,
    boundary_sources: Mapping[Bit, BoundarySource] | None = None,
) -> tuple[set[str], set[Bit]]:
    """The acknowledge walk of :func:`_has_dst_to_src_feedback`, from a
    payload register's hold-control bits ``control``.

    Returns ``(domains, undriven)``: the clock domains of the registers
    the walk reached, and the bits it stopped at for want of a driver
    (ports, abstracted blocks' pins). With ``stop_at`` it returns as
    soon as a register of that domain is reached (the flat check: is
    there an acknowledge from the destination?); without it the walk is
    exhaustive within its budgets — what a greybox publishes for an
    output register whose destination only the parent knows
    (rtl-buddy-cdc#408).
    """
    if fanin_cache is None:
        fanin_cache = {}
    seen = set() if seen is None else seen
    reached: set[str] = set()
    undriven: set[Bit] = set()

    def fanin_of(f: Flop) -> set[str]:
        hit = fanin_cache.get(f.cell.name)
        if hit is None:
            bits = _flop_functional_fanin_bits(f)
            hit = _backward_flop_fanin(module, bits, bit_drivers) if bits else set()
            fanin_cache[f.cell.name] = hit
        return hit

    # (register, source-domain hops, relay hops) on the path to it.
    frontier: list[tuple[Flop, int, int]] = []

    def visit(names: set[str], src_hops: int, relay_hops: int) -> bool:
        for ff_name in sorted(names):
            if ff_name in seen or ff_name in excluded:
                continue
            seen.add(ff_name)
            ff_domain = domains.get(ff_name)
            if ff_domain is None:
                continue
            reached.add(ff_domain)
            if ff_domain == stop_at:
                return True
            ff = flops_by_name.get(ff_name)
            if ff is None:
                continue
            if ff_domain == src_clock and relay_hops == 0:
                frontier.append((ff, src_hops + 1, 0))
            else:
                frontier.append((ff, src_hops, relay_hops + 1))
        return False

    def via_pin(bits: set[Bit]) -> bool:
        # A block output pin in the stop clock is a register there.
        if not boundary_sources:
            return False
        for b in bits:
            src = boundary_sources.get(b)
            if src is not None and src.clock is not None:
                reached.add(src.clock)
                if src.clock == stop_at:
                    return True
        return False

    first = _backward_flop_fanin(module, control, bit_drivers, undriven=undriven)
    if visit(first, 0, 0) or via_pin(undriven):
        return reached, undriven
    while frontier:
        level, frontier = frontier, []
        for f, src_hops, relay_hops in level:
            if relay_hops == 0 and src_hops >= max_flop_hops:
                continue
            if relay_hops >= max_relay_hops:
                continue
            bits = (
                _flop_functional_fanin_bits(f)
                if stop_at is None or boundary_sources
                else ()
            )
            if bits:
                # The pins behind each register: what an exhaustive walk
                # publishes, and where an abstracted block's pin answers.
                behind: set[Bit] = set()
                _backward_flop_fanin(module, bits, bit_drivers, undriven=behind)
                undriven |= behind
                if via_pin(behind):
                    return reached, undriven
            if visit(fanin_of(f), src_hops, relay_hops):
                return reached, undriven
    return reached, undriven


def _ack_walk_excluded(ctx: _RuleContext) -> frozenset[str]:
    """Registers that are never an acknowledge however they are wired:
    clock dividers and reset synchronisers (rtl-buddy-cdc#359)."""
    return (ctx.clock_network_cells | ctx.reset_synchronizers) & frozenset(
        f.cell.name for f in ctx.flops
    )


def check_cdc_012(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-012 — Functional data-hold on a gated multi-bit crossing.

    CDC-004's gated-bus exemption accepts a multi-bit crossing whose
    destination only latches data when a destination-domain enable
    allows it (mux-on-D with sync'd select, or ``$dffe`` with sync'd
    ``EN``). That structural shape is necessary but not sufficient
    for a signoff-clean crossing: it ensures the destination samples
    on a clean enable, but does not ensure that the *source payload*
    is stable across the enable's sync-chain latency.

    The bug pattern: source registers a new payload every src_clk
    cycle, asserts a request, the request propagates through a 2FF
    synchroniser into the destination, and the destination latches
    the payload it sees ``N`` dst_clk cycles after the original
    request. By that time the source payload may have advanced one
    or more times. The destination captures an incoherent value —
    not the payload that motivated the original request.

    The textbook fix is a req/ack handshake: the source holds the
    payload (and the request) until a synced-back ack proves the
    destination has sampled. The handshake's structural marker is a
    src-clock flop in the source payload register's fanin whose own
    input fanin reaches a dst-clock flop's ``Q`` — the ``ack_sync``
    register. CDC-012 stays silent whenever that feedback path is
    reachable from *this crossing's* source flop.

    Detection (v1):

    * Multi-bit (`width > 1`) async crossing with a non-trivial src
      flop.
    * Crossing passes :func:`_is_gated_bus_crossing` (so CDC-004 is
      silent — without that the crossing is already flagged
      elsewhere; CDC-012 does not duplicate CDC-004's territory).
    * The source flop's register-neighbourhood has no path back to a
      ``dst_clock`` flop (no handshake feedback) — see
      :func:`_has_dst_to_src_feedback`.

    Suppressed when either endpoint of the crossing is tagged
    ``(* cdc_handshake *)`` (issue #247): the attribute vouches a
    sanctioned req/ack primitive whose synced-back ack holds the
    payload, which is precisely CDC-012's hold guarantee — but the
    structural feedback walk can't always see the in-primitive ack, so
    the annotation is honoured directly (as CDC-001/013/014/020 do).

    Severity ``warning`` — the rule's structural heuristic for
    "handshake present" can't see application-level guarantees (e.g. a
    slow-write config-register bus where the host writes once and waits
    many src cycles), which correctly trip the rule. ``warning`` invites
    review rather than declaring an unambiguous bug.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)

    out: list[Violation] = []
    flops_by_name = {f.cell.name: f for f in ctx.flops}
    # Feedback presence is a crossing-level property: cache per source
    # flop, not per domain pair. A per-domain-pair cache would let one
    # crossing's handshake silence an unrelated broken crossing between
    # the same clocks (rtl-buddy-cdc#239).
    feedback_cache: dict[str, bool] = {}
    fanin_cache: dict[str, set[str]] = {}
    excluded: frozenset[str] | None = None

    for c in crossings:
        if c.src_clock == UNCONSTRAINED_SENTINEL:
            continue
        if c.width <= 1:
            continue
        if c.src_flop is None:
            # A register behind an abstracted block's output pin
            # (rtl-buddy-cdc#408): judged off the pin's published facts.
            v = _cdc_012_boundary(module, c, ctx, flops_by_name, fanin_cache)
            if v is not None:
                out.append(v)
            continue
        if not (
            _is_gated_bus_crossing(
                module, c, ctx.domains, ctx.bit_drivers, ctx.reader_counts
            )
            or _gated_into_boundary(c, ctx)
        ):
            continue
        # Gray-encoded sources are exempt: at most one bit changes
        # per src cycle, so any dst-side sample mid-transition lands
        # on either the previous gray code or the next — never an
        # incoherent mix. CDC-012's failure mode doesn't apply.
        # Honour both the structural detector (canonical
        # ``g = b ^ (b >> 1)`` shape in src fanin) and the
        # ``(* cdc_gray *)`` user annotation.
        if c.src_flop.cell.name in ctx.user_grays:
            continue
        if _is_gray_encoded_source(module, c.src_flop, ctx.bit_drivers):
            continue
        # A (* cdc_handshake *)-vouched req/ack primitive holds the
        # source payload via its synced-back ack/backpressure until the
        # destination captures — exactly the guarantee CDC-012 checks
        # for. The structural feedback walk can't always see the
        # in-primitive ack (it depends on how the toggle/ack flops lower,
        # and differs across frontends), so honour the annotation the
        # same way CDC-001/013/014/020 do (#247). Either endpoint of the
        # crossing being a tagged participant marks the whole crossing as
        # part of the sanctioned primitive.
        if (
            c.src_flop.cell.name in ctx.user_handshakes
            or c.dst_flop.cell.name in ctx.user_handshakes
        ):
            continue
        key = c.src_flop.cell.name
        if key not in feedback_cache:
            if excluded is None:
                excluded = _ack_walk_excluded(ctx)  # once, on the first candidate
            feedback_cache[key] = _has_dst_to_src_feedback(
                module,
                c,
                ctx.domains,
                ctx.bit_drivers,
                flops_by_name,
                excluded=excluded,
                fanin_cache=fanin_cache,
                boundary_sources=ctx.boundary_sources or None,
            )
        if feedback_cache[key]:
            continue
        out.append(_cdc_012_violation(c, c.src_flop.name, c.src_flop.cell.name))
    return out


def _cdc_012_violation(c: Crossing, src: str, cell_name: str) -> Violation:
    return Violation(
        rule_id="CDC-012",
        severity="warning",
        message=(
            f"functional data-hold risk on {src!r} "
            f"→ {c.dst_flop.name!r}: {c.width}-bit gated bus "
            f"crossing from {c.src_clock!r} to {c.dst_clock!r} "
            f"has no synced-back handshake between the two "
            f"domains. The destination's enable is "
            f"synchronised, but nothing keeps the source "
            f"payload stable while the enable is in flight — "
            f"a payload change between request and capture "
            f"silently corrupts the latched value. Add a "
            f"req/ack handshake: hold the source payload "
            f"until an ack from the destination "
            f"(synchronised back through a 2FF chain) "
            f"confirms the sample."
        ),
        crossing=c,
        cell_name=cell_name,
    )


def _cdc_012_boundary(
    module: Module,
    c: Crossing,
    ctx: _RuleContext,
    flops_by_name: dict[str, Flop],
    fanin_cache: dict[str, set[str]],
    assumptions: list[StubAssumption] | None = None,
) -> Violation | None:
    """CDC-012 for a crossing launched from an abstracted block's output
    pin (rtl-buddy-cdc#408) — the flat check, with the payload register
    behind the pin read off :class:`BoundarySource`.

    A greybox publishes, for an output one multi-bit register drives
    whole, the register's gray / tag marks and where its load / hold
    control's acknowledge walk goes inside the block
    (:attr:`DriverFacts.hold_domains` / ``hold_pins``): there is an
    acknowledge when the destination clock is among the domains reached
    inside, or when the parent's walk from the pins the inside walk
    leaves through reaches a destination register. A greybox output no
    single register drives publishes nothing about the payload, so the
    parent's walk starts from every non-clock input pin of the instance:
    an acknowledge entering the block anywhere is taken as holding it.

    A bodyless stub (rtl-buddy-cdc#411) has no body to say either; it is
    read the same way (an acknowledge entering anywhere holds the payload),
    and when that reading is what keeps CDC-012 quiet a
    :class:`StubAssumption` is appended to ``assumptions``. A
    ``// rbcdc: stub <module>.<port> hold=<pins>`` pragma replaces the
    reading: the acknowledge from the destination has to enter on the
    pins it names (``hold=none``: the payload is not held).
    """
    bsrc = _boundary_source_of(c, ctx)
    if bsrc is None or c.src_boundary is None:
        return None
    if not _is_gated_bus_crossing(
        module, c, ctx.domains, ctx.bit_drivers, ctx.reader_counts
    ):
        return None
    if c.dst_flop.cell.name in ctx.user_handshakes:
        return None
    drv = bsrc.driver
    if drv is not None and (drv.gray or drv.marks & {"gray", "handshake"}):
        return None
    inst = c.src_boundary[0]
    cell = module.cells[inst]
    clock_pins = ctx.boundary_clock_pins.get(inst, frozenset())
    data_pins = sorted(
        p for p in cell.connections if not cell.is_output_pin(p) and p not in clock_pins
    )

    def acked(pins: Iterable[str]) -> bool:
        bits = tuple(
            b for p in pins for b in cell.connections.get(p, ()) if isinstance(b, int)
        )
        if not bits:
            return False
        reached, _ = _ack_walk(
            module,
            bits,
            c.src_clock,
            ctx.domains,
            ctx.bit_drivers,
            flops_by_name,
            stop_at=c.dst_clock,
            excluded=_ack_walk_excluded(ctx),
            fanin_cache=fanin_cache,
        )
        return c.dst_clock in reached

    if bsrc.stub is not None and bsrc.stub_hold is not None:
        # A ``// rbcdc: stub … hold=`` declaration (rtl-buddy-cdc#411): the
        # payload is held for an acknowledge on the pins it names, so one
        # from the destination has to enter there.
        if acked(bsrc.stub_hold):
            return None
        port = c.src_boundary[1]
        v = _cdc_012_violation(c, c.src_name, inst)
        named = ", ".join(f"`{p}`" for p in bsrc.stub_hold) or "none"
        return replace(
            v,
            message=v.message
            + (
                f" Stub `{bsrc.stub}` is declared to hold `{port}` for an "
                f"acknowledge on {named}, and none from {c.dst_clock!r} "
                f"enters there."
            ),
        )
    if drv is not None and drv.width > 1:
        if c.dst_clock in drv.hold_domains:
            return None
        pins: Iterable[str] = drv.hold_pins
    else:
        pins = data_pins
    if not acked(pins):
        return _cdc_012_violation(c, c.src_name, inst)
    if bsrc.stub is not None and assumptions is not None:
        # An undeclared stub is taken to hold the payload because an
        # acknowledge enters it: say so (rtl-buddy-cdc#411).
        port = c.src_boundary[1]
        entering = [p for p in data_pins if acked((p,))]
        v = _cdc_012_violation(c, c.src_name, inst)
        assumptions.append(
            StubAssumption(
                rule_id="CDC-012",
                instance=inst,
                module=bsrc.stub,
                port=port,
                message=(
                    f"stub `{inst}` (`{bsrc.stub}`) is taken to hold `{port}` "
                    f"because an acknowledge from {c.dst_clock!r} enters it on "
                    f"{', '.join(f'`{p}`' for p in entering)}; a bodyless stub "
                    f"declares nothing. If it does not hold the payload, CDC-012 "
                    f"applies: {v.message} Declare it next to the stub: "
                    f"`// rbcdc: stub {bsrc.stub}.{port} "
                    f"hold={','.join(entering)}` (checked: the acknowledge must "
                    f"enter there) or `hold=none` — or analyse it with --greybox."
                ),
            )
        )
    return None


def check_cdc_014(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-014 — Combinational logic *between* synchroniser stages.

    Distinct hazard from CDC-003 (comb feeding the chain's first
    stage). Here the offending shape is::

        async_signal → stage_1 → gate → stage_2.D

    The gate is the bug: stage_1's Q may still be metastable when the
    gate output is sampled by stage_2 on the next clock edge, so
    the gate output can be a transient mix. The full clock period
    of resolution time the user thinks they're buying is destroyed
    by the gate's propagation delay budget.

    Detection reuses :func:`_chain_has_inter_stage_comb` — the same
    helper CDC-001 consults for its deferral when ``_sync_chain_depth``
    says "depth = 1" but a follow-on flop *is* present behind a gate.
    Severity ``error`` — same physics class as CDC-001 (silently
    broken synchroniser).

    Suppression follows the existing user-vetted hatch:
    ``(* cdc_sync *)`` on the chain head asserts user intent, and the
    rule skips the chain.

    Single-bit only — multi-bit syncs collapse into per-bit chains in
    the netlist and the inter-stage helper keys off a 1-bit head;
    multi-bit support is a follow-up if/when the case shows up.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []

    for c in crossings:
        if c.width != 1:
            continue
        head = c.dst_flop
        if head.cell.name in ctx.user_syncs:
            continue
        if head.cell.name in ctx.user_handshakes:
            continue  # (* cdc_handshake *) — post-capture decode comb is datapath (#247)
        nxt = _inter_stage_comb_name(head, ctx)
        if nxt is None:
            continue
        violations.append(
            Violation(
                rule_id="CDC-014",
                severity="error",
                message=(
                    f"combinational logic between synchroniser stages on "
                    f"{c.src_clock} → {c.dst_clock}: head {head.name} "
                    f"feeds a comb cell whose output reaches {nxt} "
                    f"(same clock domain). The gate's propagation delay "
                    f"can sample a metastable head output, destroying the "
                    f"full-cycle resolution time the chain was meant to "
                    f"provide. Remove the gate and place it after the "
                    f"chain's final stage."
                ),
                crossing=c,
                cell_name=head.cell.name,
            )
        )
    return violations


def check_cdc_015(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-015 — Sync chain asynchronously reset from a foreign clock domain.

    A synchroniser whose resolving flops are released by an async
    reset from a *different* clock domain cannot reach steady state
    on its own clock — every foreign-domain reset deassertion races
    the dst-domain clock edge, restoring the flops at an arbitrary
    point in pointer-value space.

    CDC-shaped framing for the same underlying structural shape
    RDC-001 detects on the reset path: the offended structure is a
    synchroniser, the fix is "use dst_clk's reset for the chain", not
    "add a reset synchroniser to the reset path". The two findings
    are independent and can coexist — users can act on either one.

    Walks each crossing's chain via :func:`_sync_chain_flops` and
    checks every asynchronous control pin of every chain flop
    (``ResetDomain.controls``: ``ARST``, ``ALOAD``, a set / clear flop's
    ``CLR`` and ``SET``, rtl-buddy-cdc#390), each on the signal it acts
    on (:func:`~rtl_buddy_cdc.reset_domain.effective_control_bit`), the
    pins RDC-001 walks. Fires (one finding per chain) when any of them
    reaches back to a flop in a clock domain async to ``c.dst_clock``. Suppressed when the chain
    head is ``(* cdc_sync *)``-marked — user vouches for the chain
    shape including its reset routing.

    Single-bit only — multi-bit chain support is deferred (multi-bit
    syncs typically use the same reset on every lane, so the framing
    should generalise without much code).
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []
    reported_heads: set[str] = set()

    def _async(a: str, b: str) -> bool:
        if clock_spec is None:
            return a != b
        # Both are ``ctx.domains`` values (or the crossing's clocks),
        # already canonical clock names since rtl-buddy-cdc#358:
        # renaming them through ``clock_for_port`` again would map a
        # clock named after another clock's port to the wrong clock.
        return clock_spec.are_async(a, b)

    inside: list[tuple[ResetPinFact, Bit, _Sources]] | None = None
    for c in crossings:
        if c.width != 1:
            continue
        head = c.dst_flop
        if head.cell.name in reported_heads:
            continue
        if head.cell.name in ctx.user_syncs:
            continue
        # Joined across abstracted blocks (rtl-buddy-cdc#405): stages
        # inside a block reset from one of its pins are judged on what
        # drives the pin in the parent.
        stages = [
            name for name, _edge in _joined_chain_stages(module, head, c.dst_clock, ctx)
        ]
        if len(stages) < 2:
            continue

        offending: set[tuple[str, str]] = set()
        pins: set[str] = set()
        if inside is None:
            inside = _boundary_reset_arrivals(module, ctx, _ASYNC_LABELS)
        names = set(stages)
        for fact, _bit, sources in inside:
            if fact.flop not in names:
                continue
            label = fact.pin
            for src_name, (src_clk, _bnd) in sources.items():
                if src_clk is None or src_clk == c.dst_clock:
                    continue
                if not _async(src_clk, c.dst_clock):
                    continue
                offending.add((src_name, src_clk))
                pins.add(label)
        for name in stages:
            rd = ctx.reset_domains.get(name)
            for ctl in rd.controls if rd is not None else ():
                sources = _backward_sources(module, ctl.bits, ctx)
                for src_name, (src_clk, _bnd) in sources.items():
                    if src_clk is None or src_clk == c.dst_clock:
                        continue
                    if not _async(src_clk, c.dst_clock):
                        continue
                    offending.add((src_name, src_clk))
                    pins.add(_ASYNC_PIN_LABEL[ctl.pin.role])

        if not offending:
            continue
        reported_heads.add(head.cell.name)
        srcs_desc = ", ".join(f"{name} ({clk})" for name, clk in sorted(offending))
        violations.append(
            Violation(
                rule_id="CDC-015",
                severity="error",
                message=(
                    f"synchroniser chain in {c.dst_clock} (head "
                    f"{head.name}) has {'/'.join(sorted(pins))} driven by "
                    f"foreign-domain "
                    f"source(s): {srcs_desc}. The chain cannot reach "
                    f"steady state because its resolving flops are "
                    f"asynchronously released by a reset that is not "
                    f"in {c.dst_clock}'s reset tree. Use {c.dst_clock}'s "
                    f"reset (or a reset synchronised into "
                    f"{c.dst_clock}) for the sync chain."
                ),
                crossing=c,
                cell_name=head.cell.name,
            )
        )
    return violations


def _clk_polarity(flop: Flop) -> int:
    """Return 1 for posedge / 0 for negedge.

    Resolution order:

    1. Parametric Yosys FF cells (``$dff`` / ``$adff`` / ``$sdff`` /
       ``$dffe`` / etc.) — read the ``CLK_POLARITY`` parameter.
       Yosys encodes scalar params as ``"0"`` or ``"1"``.
    2. Gate-level cells (``$_DFF_N_``, ``$_DFF_NN0_``, ``$_DFFE_PP0P_``,
       ``$_SDFFE_PP0P_``, ``$_ALDFF_*_``, …) — the first letter of the
       type suffix is the clock edge (``P`` / ``N``), decoded by
       :func:`cells.parse_gate_storage_cell`.
    3. Fall back to positive — unknown cell types are treated as
       posedge, which keeps the rule false-negative-biased on
       library cells the heuristic can't classify.
    """
    return flop_clk_polarity(flop.cell)


def _edge_str(polarity: int) -> str:
    return "posedge" if polarity == 1 else "negedge"


def check_cdc_016(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-016 — Opposite-edge synchroniser halves MTBF.

    A two-stage synchroniser whose adjacent stages sample on opposite
    edges of the same clock gives each metastable value only half a
    clock period to resolve. The mean-time-between-failure is roughly
    halved versus a same-edge chain; the failure is silent because
    the RTL looks syntactically symmetric.

    Walks each recognised sync chain starting from every crossing's
    destination flop (via :func:`_sync_chain_flops`). Fires when two
    *adjacent* flops in the chain disagree on clock-pin polarity.
    Severity ``error`` — same physics class as CDC-001 (silently
    broken synchroniser).

    Suppression composes with the existing ``(* cdc_sync *)`` escape
    hatch: a marked head asserts user intent for the whole chain and
    the rule skips it. Same dst-flop-keyed convention as CDC-001..003.
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    violations: list[Violation] = []
    reported_heads: set[str] = set()

    for c in crossings:
        if c.width != 1:
            continue
        head = c.dst_flop
        if head.cell.name in reported_heads:
            continue
        if head.cell.name in ctx.user_syncs:
            continue
        # Joined across abstracted blocks (rtl-buddy-cdc#405): a chain
        # with stages inside a greybox is checked edge by edge too.
        chain = _joined_chain_stages(module, head, c.dst_clock, ctx)
        if len(chain) < 2:
            continue
        for i in range(len(chain) - 1):
            (a, a_pol), (b, b_pol) = chain[i], chain[i + 1]
            if a_pol != b_pol:
                reported_heads.add(head.cell.name)
                violations.append(
                    Violation(
                        rule_id="CDC-016",
                        severity="error",
                        message=(
                            f"opposite-edge synchroniser on "
                            f"{c.src_clock} → {c.dst_clock}: chain "
                            f"stage {a} ({_edge_str(a_pol)}) "
                            f"and {b} ({_edge_str(b_pol)}) "
                            f"sample on different edges of "
                            f"{c.dst_clock} — halves MTBF"
                        ),
                        crossing=c,
                        cell_name=head.cell.name,
                    )
                )
                break
    return violations


def check_cdc_017(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-017 — transparent latch in a CDC path.

    A ``$dlatch`` (or gate-level ``$_DLATCH_*``) sitting between a
    source flop in clock domain A and a destination flop in clock
    domain B != A defeats CDC synchronisation:

    - During the latch's enable-active phase, a metastable source
      signal propagates *transparently* through to the destination
      flop's D pin. The latch provides no resolution time at all.
    - During the enable-inactive phase, the destination samples the
      held value — fine, but only the cycles you happen to land
      there.

    ``find_crossings`` keys off flop-to-flop fanin and stops at the
    latch (the latch's Q is not a flop output the chain walker
    follows). Without this rule the entire CDC bug is silent —
    zero crossings, zero findings — even though the destination
    flop is sampling a foreign-domain signal every cycle.

    Detection: walk every ``$dlatch`` / ``$_DLATCH_*`` cell. For
    each, identify the dst flop reading its Q (direct D-pin fanin
    on a single-bit follow-on flop) and the src flop driving its
    D (via :func:`_backward_flop_fanin`). If src_clock !=
    dst_clock — fire.

    Severity ``error`` — same physics class as CDC-001 (silently
    broken synchroniser). Suppressed when the destination flop is
    marked ``(* cdc_sync *)`` (user vouches for the shape — e.g. a
    latch-based glitchless mux that's safe by other arguments).
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)

    violations: list[Violation] = []
    # Dedup at (latch_cell, src_clock, dst_clock) so a multi-bit
    # latch reaches the user as one finding, not N.
    seen: set[tuple[str, str, str]] = set()

    for cell in module.cells.values():
        if not is_latch_cell(cell.type):
            continue
        q_bits = cell.connections.get("Q", ())
        d_bits = cell.connections.get("D", ())
        if not q_bits or not d_bits:
            continue

        # Identify the dst flop(s) reading this latch's Q.
        dst_clocks: dict[str, Flop] = {}
        for q_bit in q_bits:
            if not isinstance(q_bit, int):
                continue
            dst = ctx.d_bit_to_single_bit_flop.get(q_bit)
            if dst is None:
                continue
            if dst.cell.name in ctx.user_syncs:
                continue  # user-vouched destination
            dst_clk = ctx.domains.get(dst.cell.name)
            if dst_clk is None:
                continue
            dst_clocks.setdefault(dst_clk, dst)
        if not dst_clocks:
            continue

        # Identify the src flop(s) driving this latch's D, walking
        # back through any intermediate comb.
        d_int_bits = tuple(b for b in d_bits if isinstance(b, int))
        if not d_int_bits:
            continue
        src_flop_names = _backward_flop_fanin(module, d_int_bits, ctx.bit_drivers)
        if not src_flop_names:
            continue
        src_clocks: dict[str, str] = {}
        for src_name in src_flop_names:
            src_clk = ctx.domains.get(src_name)
            if src_clk is None:
                continue
            src_clocks.setdefault(src_clk, src_name)
        if not src_clocks:
            continue

        for dst_clk, dst_flop in dst_clocks.items():
            for src_clk, src_name in src_clocks.items():
                if src_clk == dst_clk:
                    continue
                key = (cell.name, src_clk, dst_clk)
                if key in seen:
                    continue
                seen.add(key)
                violations.append(
                    Violation(
                        rule_id="CDC-017",
                        severity="error",
                        message=(
                            f"transparent latch in CDC path "
                            f"{src_clk} → {dst_clk}: latch "
                            f"{cell.name} feeds destination flop "
                            f"{dst_flop.name} (in {dst_clk}) from "
                            f"source flop {src_name} (in {src_clk}). "
                            f"During the latch's enable-active phase "
                            f"the foreign-domain signal propagates "
                            f"transparently to the destination — no "
                            f"metastability resolution. Replace the "
                            f"latch with a 2FF synchroniser flop chain "
                            f"on {dst_clk}."
                        ),
                        cell_name=cell.name,
                    )
                )

    # A latch inside an abstracted block that drives its output pin
    # directly (rtl-buddy-cdc#405): the greybox body names it and the
    # clock its D is launched from; the destination is the parent flop
    # reading the pin.
    for bit, src in sorted(ctx.boundary_sources.items(), key=lambda kv: str(kv[0])):
        if src.latch is None:
            continue
        latch_name, src_clk = src.latch
        dst = ctx.d_bit_to_single_bit_flop.get(bit)
        if dst is None or dst.cell.name in ctx.user_syncs:
            continue
        dst_clk = ctx.domains.get(dst.cell.name)
        if dst_clk is None or dst_clk == src_clk:
            continue
        inst = src.label.rpartition(".")[0]
        key = (f"{inst}.{latch_name}", src_clk, dst_clk)
        if key in seen:
            continue
        seen.add(key)
        violations.append(
            Violation(
                rule_id="CDC-017",
                severity="error",
                message=(
                    f"transparent latch in CDC path {src_clk} → {dst_clk}: "
                    f"latch {latch_name} inside abstracted block {inst} "
                    f"drives its output {src.label}, which feeds destination "
                    f"flop {dst.name} (in {dst_clk}) from a source launched "
                    f"in {src_clk}. During the latch's enable-active phase "
                    f"the foreign-domain signal propagates transparently to "
                    f"the destination — no metastability resolution. Replace "
                    f"the latch with a 2FF synchroniser flop chain on "
                    f"{dst_clk}."
                ),
                cell_name=inst,
            )
        )

    # A latch inside an abstracted block that an input pin feeds on its D,
    # read by a flop inside (rtl-buddy-cdc#408): the greybox body names
    # the latch and the flop; the sources are the parent flops driving
    # the pin. The pin seeds no boundary sink — flat, the crossing walk
    # stops at the latch too.
    for label, facts in sorted(ctx.boundary_pin_facts.items()):
        if not facts.latch_feeds:
            continue
        inst, _, pin = label.rpartition(".")
        bits = tuple(
            b for b in module.cells[inst].connections.get(pin, ()) if isinstance(b, int)
        )
        sources = _backward_sources(module, bits, ctx)
        for latch_name, dst_name, dst_clk in facts.latch_feeds:
            for src_name, (src_clk, _bnd) in sorted(sources.items()):
                if src_clk is None or src_clk == dst_clk:
                    continue
                key = (f"{inst}.{latch_name}", src_clk, dst_clk)
                if key in seen:
                    continue
                seen.add(key)
                violations.append(
                    Violation(
                        rule_id="CDC-017",
                        severity="error",
                        message=(
                            f"transparent latch in CDC path {src_clk} → "
                            f"{dst_clk}: latch {latch_name} inside abstracted "
                            f"block {inst}, fed from its input {label}, feeds "
                            f"destination flop {inst}.{dst_name} (in "
                            f"{dst_clk}) from source {src_name} (in "
                            f"{src_clk}). During the latch's enable-active "
                            f"phase the foreign-domain signal propagates "
                            f"transparently to the destination — no "
                            f"metastability resolution. Replace the latch with "
                            f"a 2FF synchroniser flop chain on {dst_clk}."
                        ),
                        cell_name=inst,
                    )
                )
    return violations


# CDC-019 group key of a bit-blasted decoder: its output vector's netname.
_NET_GROUP_PREFIX = "\0net:"


def _decoder_desc(group: str) -> str:
    if group.startswith(_NET_GROUP_PREFIX):
        name = group[len(_NET_GROUP_PREFIX) :]
        return f"the bit-blasted comb logic driving {name!r}"
    return f"comb cell {group}"


def _bit_vector_names(module: Module) -> dict[Bit, str]:
    """Each net bit -> the narrowest public multi-bit netname holding it
    (ties broken by name). One pass over the netnames."""
    best: dict[Bit, tuple[int, str]] = {}
    for nn in module.netnames.values():
        if len(nn.bits) < 2 or nn.name.startswith("$"):
            continue
        rank = (len(nn.bits), nn.name)
        for b in nn.bits:
            if isinstance(b, int):
                cur = best.get(b)
                if cur is None or rank < cur:
                    best[b] = rank
    return {b: name for b, (_n, name) in best.items()}


# Memory read-port cell types. ``proc`` lowers a constant ``case`` table
# that covers every select value (a full one-hot decoder, a lookup table)
# to a ROM: a ``$meminit`` plus an asynchronous ``$memrd_v2`` whose
# ``DATA`` is the decoded vector (``$memrd`` on older netlists).
_MEMRD_CELL_TYPES: frozenset[str] = frozenset({"$memrd", "$memrd_v2"})


def _async_rom_read_drivers(module: Module) -> dict[Bit, str]:
    """Map each ``DATA`` bit of an *asynchronous* memory read port to the
    read-port cell (rtl-buddy-cdc#344).

    :func:`_bit_drivers` only knows ``Y`` / ``Q``, so a decoder Yosys
    turned into a ROM has no driver there and CDC-019 cannot see the
    lanes share it. An asynchronous read (``CLK_ENABLE`` = 0) is
    combinational logic of its address, exactly like the ``$pmux`` the
    slang frontend keeps for the same source. A clocked read port is a
    register stage, not a decoder, and is left out.
    """
    out: dict[Bit, str] = {}
    for cell in module.cells.values():
        if cell.type not in _MEMRD_CELL_TYPES:
            continue
        if parse_param_int(cell.parameters.get("CLK_ENABLE", "0")) != 0:
            continue
        for b in cell.connections.get("DATA", ()):
            if isinstance(b, int):
                out[b] = cell.name
    return out


def check_cdc_019(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-019 — Independently-synced one-hot decode across CDC.

    Fires when N≥2 single-bit source-domain flops sharing a common
    combinational driver (a one-hot decoder, priority arbiter, case-
    statement output, etc.) each have an async crossing to flops in
    the same destination clock domain. CDC-004 misses this shape
    because each source flop is structurally 1-bit — the lanes are
    *related* in the comb logic upstream, but the multi-bit-bus
    detector only sees N independent 1-bit crossings.

    The destination side sees a vector of independently-resolved
    bits. Every transition where ≥2 source bits change simultaneously
    can be sampled as an *intermediate* value at the destination
    (e.g. a 4-bit one-hot transitioning ``0001 → 0100`` can be
    sampled as ``0101`` or ``0000`` when the per-lane sync chains
    resolve out of phase).

    Severity ``warning`` — the pattern is sometimes intentional
    (e.g. one-hot encodings where the destination only reads one bit
    at a time, or where a separate handshake gates the dst sample).
    The textbook fixes are (a) gray-code the source (`(* cdc_gray *)`
    on the registering flops, or refactor to encode the value rather
    than the decoded one-hot) or (b) add a req/ack handshake so the
    destination only samples after the source guarantees the lanes
    are stable together.

    Detection groups by ``(driver_comb_cell, dst_clock)``: one
    finding per shared decoder per destination domain, listing every
    affected lane.

    Suppressed when:

    * any source flop is marked ``(* cdc_gray *)`` (user vouches the
      multi-bit coherence is handled),
    * any source flop is marked ``(* cdc_static *)`` (quasi-static
      doesn't transition),
    * any source flop is marked ``(* cdc_sync *)`` (the flop is itself
      a vetted sync stage and the rule's framing doesn't apply), or
    * the immediate driver is itself a flop (chained registers are
      CDC-001 / CDC-002's territory, not a shared decoder).
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)

    # Group: (driver_cell_name, dst_clock) → ordered list of (src_flop_name, dst_flop_name)
    # Use dict-of-lists keyed by src_name to dedupe lanes coming through
    # multiple crossings to the same dst clock.
    groups: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    suppressed_groups: set[tuple[str, str]] = set()
    memo: dict[str, dict[Bit, str]] = {}
    # Lane label -> anchoring cell, for a lane behind an abstracted
    # block's output pin (rtl-buddy-cdc#405): the register is in the block.
    boundary_lanes: dict[str, str] = {}

    for crossing in crossings:
        if crossing.src_flop is None:
            # A register behind an abstracted block's output pin, whose
            # decoder the greybox body named.
            bsrc = _boundary_source_of(crossing, ctx)
            reg = bsrc.driver if bsrc is not None else None
            if bsrc is None or reg is None or reg.decoder is None:
                continue
            assert crossing.src_boundary is not None
            inst = crossing.src_boundary[0]
            group = reg.decoder
            if group.startswith(_NET_GROUP_PREFIX):
                group = f"{_NET_GROUP_PREFIX}{inst}.{group[len(_NET_GROUP_PREFIX) :]}"
            else:
                group = f"{inst}.{group}"
            key = (group, crossing.dst_clock)
            if reg.marks & {"gray", "static", "sync"}:
                suppressed_groups.add(key)
                continue
            boundary_lanes[bsrc.label] = inst
            groups[key][bsrc.label] = crossing.dst_flop.cell.name
            continue
        src_flop = crossing.src_flop
        src_name = src_flop.cell.name
        group_of = _decoder_group(module, src_flop, ctx, memo)
        if group_of is None:
            continue
        key = (group_of, crossing.dst_clock)
        # Suppression: any participating src flop tagged by the user.
        if (
            src_name in ctx.user_grays
            or src_name in ctx.user_statics
            or src_name in ctx.user_syncs
        ):
            suppressed_groups.add(key)
            continue
        groups[key][src_name] = crossing.dst_flop.cell.name

    violations: list[Violation] = []
    for (driver, dst_clock), lanes in sorted(groups.items()):
        if (driver, dst_clock) in suppressed_groups:
            continue
        if len(lanes) < 2:
            continue
        src_names = sorted(lanes.keys())
        lane_desc = ", ".join(src_names[:4]) + (
            f", ... ({len(src_names)} lanes total)" if len(src_names) > 4 else ""
        )
        violations.append(
            Violation(
                rule_id="CDC-019",
                severity="warning",
                message=(
                    f"independently-synced one-hot decode across CDC: "
                    f"{_decoder_desc(driver)} drives {len(src_names)} separate WIDTH=1 "
                    f"source flops ({lane_desc}) that each cross independently "
                    f"to clock domain {dst_clock}. The shared decoder makes "
                    f"the lanes change together at the source, but each "
                    f"destination sync chain resolves on its own schedule — "
                    f"intermediate combinations the encoder never emits can "
                    f"appear transiently at the destination. Fix: gray-code "
                    f"the source (mark the registering flops `(* cdc_gray *)` "
                    f"or refactor to encode the value rather than the decoded "
                    f"one-hot), or gate the destination sample behind a "
                    f"req/ack handshake."
                ),
                cell_name=boundary_lanes.get(src_names[0], src_names[0]),
            )
        )
    return violations


def _decoder_group(
    module: Module, src_flop: Flop, ctx: _RuleContext, memo: dict[str, dict[Bit, str]]
) -> str | None:
    """The shared combinational driver CDC-019 groups ``src_flop`` under.

    A comb cell with two or more output bits drives the flop's 1-bit
    ``D`` (or, from the yosys frontend, an async ROM read lowered from a
    full ``case`` decoder); at gate level, the multi-bit netname the
    lane's one-bit gate drives a bit of (``_NET_GROUP_PREFIX`` + name).
    ``None`` when the flop is no decoder lane. ``memo`` caches the two
    module-wide indexes across calls.
    """
    src_d = src_flop.d
    if len(src_d) != 1 or not isinstance(src_d[0], int):
        return None  # multi-bit source is CDC-004's domain
    drv = ctx.bit_drivers.get(src_d[0])
    if drv is None:
        # A full ``case`` decoder the yosys frontend lowered to a ROM
        # drives the lanes from an async ``$memrd`` ``DATA`` port.
        if "rom" not in memo:
            memo["rom"] = _async_rom_read_drivers(module)
        rom_cell = memo["rom"].get(src_d[0])
        if rom_cell is None:
            return None
        drv = (rom_cell, "DATA", 0)
    drv_cell_name, drv_port, _drv_idx = drv
    if drv_port not in ("Y", "DATA"):
        return None  # only true comb-cell outputs count
    drv_cell = module.cells.get(drv_cell_name)
    if drv_cell is None or is_ff_cell(drv_cell.type):
        return None
    # Decoder shape requires the driver cell to have ≥2 output bits
    # — a WIDTH=1 gate fanning out to multiple flops is just normal
    # fan-out, not a one-hot decode.
    y_bits = drv_cell.connections.get(drv_port, ())
    if len([b for b in y_bits if isinstance(b, int)]) >= 2:
        return drv_cell_name
    # Gate level (rtl-buddy-cdc#337): ``techmap`` / ``abc`` split
    # the decoder into one gate per lane, but its output vector
    # survives as a multi-bit netname (``one_hot``). Lanes whose
    # one-bit gate drives a bit of the same vector share it.
    if not drv_cell.type.startswith("$_"):
        return None
    if "vec" not in memo:
        memo["vec"] = _bit_vector_names(module)
    vec = memo["vec"].get(src_d[0])
    return None if vec is None else f"{_NET_GROUP_PREFIX}{vec}"


def check_cdc_020(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-020 — Sliced-bus reconvergence across CDC.

    Fires when a genuinely-multi-bit source flop (``WIDTH≥2``) has
    its bits sliced into N≥2 width=1 crossings that each independently
    cross to flops in the same destination clock domain. CDC-004
    misses this shape because each crossing's width is 1 — the
    multi-bit-bus detector's ``width <= 1`` skip drops every per-lane
    crossing even though the source bus is genuinely multi-bit.

    Sibling of CDC-019: same per-lane-independent-sync hazard, but the
    source is a true multi-bit register rather than a shared
    combinational decoder. The destination resolves each lane on its
    own schedule, so transitions where ≥2 source bits change
    simultaneously can be sampled at the destination as intermediate
    combinations the source never emits.

    Severity ``warning`` — sometimes intentional (the destination
    only reads one bit at a time, or a separate handshake gates the
    sample). Textbook fixes: gray-code the source (mark with
    ``(* cdc_gray *)``), use a handshake, or replace the per-lane
    sync chains with a single multi-bit sync chain.

    Detection groups by ``(src_flop, dst_clock)``: one finding per
    affected source register per destination domain, listing every
    sliced lane. A *lane* is a crossing narrower than the source
    (``width < len(src.q)``); a crossing that lands the whole bus on one
    destination is a bus crossing, CDC-004's to judge, and is not
    counted (rtl-buddy-cdc#386: two gated full-width captures of one held
    payload are two properly gated buses, not a sliced one).

    Suppressed when:

    * source flop is marked ``(* cdc_gray *)`` (gray-coded bus
      handles per-bit coherence) or ``(* cdc_static *)`` (quasi-
      static), or
    * source flop is structurally gray-encoded
      (:func:`_is_gray_encoded_source`) and at least one per-lane
      destination is a multi-bit sync first stage
      (:func:`_is_multibit_sync_first_stage`).
    """
    if ctx is None:
        ctx = _build_context(module, clock_spec)

    groups: dict[tuple[str, str], dict[str, Flop]] = defaultdict(dict)
    src_flop_lookup: dict[str, Flop] = {}
    # A whole register behind an abstracted block's output pin, by pin
    # label (rtl-buddy-cdc#405): a flop of the design in a flat run.
    boundary_regs: dict[str, tuple[DriverFacts, str]] = {}
    for c in crossings:
        if c.src_flop is None:
            bsrc = _boundary_source_of(c, ctx)
            reg = bsrc.driver if bsrc is not None else None
            if bsrc is None or reg is None or reg.width < 2 or c.width >= reg.width:
                continue
            assert c.src_boundary is not None
            boundary_regs[bsrc.label] = (reg, c.src_boundary[0])
            groups[(bsrc.label, c.dst_clock)][c.dst_flop.cell.name] = c.dst_flop
            continue
        src_flop = c.src_flop
        if len(src_flop.q) < 2:
            continue  # truly width-1 source — CDC-001/004's domain
        if c.width >= len(src_flop.q):
            # Not a slice: the whole bus lands on this destination, and
            # CDC-004 judges that bus crossing (gated, gray, …) as a whole.
            # Two full-width captures of one register are two bus
            # crossings, not lanes of one (rtl-buddy-cdc#386).
            continue
        src_name = src_flop.cell.name
        src_flop_lookup[src_name] = src_flop
        key = (src_name, c.dst_clock)
        groups[key][c.dst_flop.cell.name] = c.dst_flop

    violations: list[Violation] = []
    elements: dict[tuple[Bit, ...], tuple[str, int]] | None = None
    for (src_name, dst_clock), dst_map in sorted(groups.items()):
        if len(dst_map) < 2:
            continue  # not sliced — single dst recombines it natively
        if src_name in boundary_regs:
            reg, inst = boundary_regs[src_name]
            if reg.marks & {"gray", "static", "handshake"}:
                continue  # as for a flop below
            if reg.gray and any(
                _is_multibit_sync_first_stage(
                    module, dst, dst_clock, ctx.domains, ctx.flops_by_d, ctx=ctx
                )
                for dst in dst_map.values()
            ):
                continue
            violations.append(
                _cdc_020_violation(
                    f"register behind abstracted block output {src_name}",
                    reg.width,
                    dst_clock,
                    sorted(dst_map),
                    inst,
                )
            )
            continue
        src_flop = src_flop_lookup[src_name]
        if src_name in ctx.user_grays:
            continue
        if src_name in ctx.user_statics:
            continue
        if src_name in ctx.user_handshakes:
            continue  # (* cdc_handshake *) — payload held stable across req/ack window (#247)
        # Structural gray + multi-bit-sync suppression — mirrors CDC-004.
        if _is_gray_encoded_source(module, src_flop, ctx.bit_drivers) and any(
            _is_multibit_sync_first_stage(
                module, dst, dst_clock, ctx.domains, ctx.flops_by_d, ctx=ctx
            )
            for dst in dst_map.values()
        ):
            continue
        if elements is None:
            elements = element_netnames(module)
        element = elements.get(tuple(src_flop.q))
        violations.append(
            _cdc_020_violation(
                f"flop {src_name}",
                len(src_flop.q),
                dst_clock,
                sorted(dst_map),
                src_name,
                array=None if element is None else element[0],
            )
        )
    return violations


def _cdc_020_violation(
    source: str,
    width: int,
    dst_clock: str,
    lanes: list[str],
    cell_name: str,
    *,
    array: str | None = None,
) -> Violation:
    """One CDC-020 finding: ``source`` sliced into ``lanes``."""
    lane_desc = ", ".join(lanes[:4]) + (
        f", ... ({len(lanes)} lanes total)" if len(lanes) > 4 else ""
    )
    return Violation(
        rule_id="CDC-020",
        severity="warning",
        message=(
            f"sliced-bus reconvergence across CDC: source "
            f"{source} (WIDTH={width}) is sliced into "
            f"{len(lanes)} per-lane crossings to clock domain "
            f"{dst_clock} ({lane_desc}). Each lane resolves "
            f"metastability on its own schedule — transitions "
            f"where ≥2 source bits change simultaneously can be "
            f"sampled at the destination as intermediate "
            f"combinations the source never emits. Fix: gray-code "
            f"the source (mark `(* cdc_gray *)`), use a req/ack "
            f"handshake, or replace the per-lane sync chains with "
            f"a single multi-bit sync chain."
            + (
                ""
                if array is None
                else (
                    f" The source is an element of the register array "
                    f"`{array}` (rtl-buddy-cdc#414): an array written in a "
                    f"block with an asynchronous reset is registers, not a "
                    f"memory, and is judged as one only when it is exactly "
                    f"one write decode and one read mux (then CDC-026 judges "
                    f"its storage path). If this is FIFO / RAM storage, write "
                    f"it from a clocked block without a reset, or waive "
                    f"CDC-020 for `{array}` when a synchronised pointer "
                    f"protocol keeps the read word stable."
                )
            )
        ),
        cell_name=cell_name,
    )


def check_cdc_021(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-021 — Flop CLK driven by undeclared top-level port.

    Fires when a flop's ``CLK`` pin traces back to a top-level input
    port that has no ``create_clock`` declaration in the SDC. CDC-011
    is the data-pin equivalent (port reaches ``D`` without a
    ``set_input_delay -clock``); CDC-021 closes the clock-pin side.

    The failure mode is silent. An undeclared port-as-clock doesn't
    appear in any ``set_clock_groups -asynchronous`` declaration, so
    ``are_async`` returns False against every declared clock and
    ``_filter_async`` drops every crossing involving the undeclared
    domain — the rest of the rule pack stays completely silent on
    flops in that domain. CDC-021 surfaces the methodology bug
    (missing ``create_clock``) so the user can declare the clock and
    let the other rules do their job.

    Severity ``error`` — an undeclared clock disables every other
    CDC check that touches the domain; this is methodology-broken,
    not stylistic.

    Detection groups by ``(undeclared_port, list_of_consumer_flops)``:
    one finding per affected port, regardless of how many flops live
    in that domain.

    Skipped when no SDC was supplied (the existing convention: no
    SDC → no rules fire). Generated clocks declared via
    ``[get_pins ...]`` are handled implicitly — the domain name they
    yield is a clock name, not a port name, so the port-membership
    check filters them out.
    """
    if clock_spec is None:
        return []
    if ctx is None:
        ctx = _build_context(module, clock_spec)

    # All top-level input port names that appear as the source of a
    # `create_clock` (any one of its `ports` tuple).
    declared_clock_ports: set[str] = set()
    for clk in clock_spec.clocks.values():
        declared_clock_ports.update(clk.ports)

    def undeclared_port(root: str | None) -> str | None:
        """The undeclared top-level input port ``root`` names, if any."""
        if root is None or root in declared_clock_ports:
            return None
        # A bit of a port typed bit by bit roots as ``d[3]``
        # (rtl-buddy-cdc#398); the undeclared clock is still port ``d``.
        name = root_port_name(module, root)
        port = module.ports.get(name)
        if port is None or port.direction != "input":
            return None  # not a port — e.g. an internal generated clock
        if name in declared_clock_ports:
            return None  # has a create_clock — the rule's only condition fails
        return name

    undeclared: dict[str, list[str]] = defaultdict(list)
    for f in ctx.flops:
        # The raw root, not the canonical domain: on the CLI path an
        # undeclared clock port is normalised to the ``<unconstrained>``
        # sentinel, which names no port.
        port_name = undeclared_port(ctx.clock_roots.get(f.cell.name))
        if port_name is not None:
            undeclared[port_name].append(f.cell.name)
    # The clock pins of an abstracted instance stand for the flops inside
    # it: flattened, those flops are the port's consumers
    # (rtl-buddy-cdc#402).
    undeclared_pins: dict[str, list[str]] = defaultdict(list)
    for sink, root in ctx.boundary_clock_roots.items():
        port_name = undeclared_port(root)
        if port_name is not None:
            undeclared_pins[port_name].append(sink)

    def listing(names: list[str], one: str, many: str) -> str:
        if len(names) == 1:
            return f"{one} {names[0]}"
        return (
            f"{len(names)} {many} ({', '.join(names[:3])}"
            + (", ..." if len(names) > 3 else "")
            + ")"
        )

    violations: list[Violation] = []
    for port_name in sorted(undeclared.keys() | undeclared_pins.keys()):
        flop_names = sorted(set(undeclared.get(port_name, ())))
        pin_names = sorted(set(undeclared_pins.get(port_name, ())))
        parts = []
        if flop_names:
            parts.append(listing(flop_names, "flop", "flops"))
        if pin_names:
            parts.append(
                listing(
                    pin_names,
                    "the clock pin of abstracted instance",
                    "clock pins of abstracted instances",
                )
            )
        consumer_desc = " and ".join(parts)
        # A pin anchors as a boundary sink does (``u_ip.clk``), so the
        # finding sits under the instance the flattened run names.
        anchor = flop_names[0] if flop_names else pin_names[0]
        violations.append(
            Violation(
                rule_id="CDC-021",
                severity="error",
                message=(
                    f"flop CLK driven by undeclared port: "
                    f"top-level input port '{port_name}' drives "
                    f"{consumer_desc} but has no create_clock "
                    f"declaration in the SDC. All other CDC checks "
                    f"that touch this domain are silently skipped "
                    f"(undeclared clocks don't appear in any async "
                    f"group, so cross-domain crossings are dropped "
                    f"before any rule sees them). Add "
                    f"`create_clock -name {_tcl_word(port_name)} -period "
                    f"{SDC_HINT_PERIOD} [get_ports {_sdc_port_word(port_name)}]` "
                    f"to the SDC (the {SDC_HINT_PERIOD} period is a "
                    f"placeholder: set the clock's real period)."
                ),
                cell_name=anchor,
            )
        )
    return violations


# CDC-018 default chain-depth threshold. A 2FF sync is the textbook
# minimum (so chains of depth 2 or 3 are accepted); chains of depth
# 4+ are flagged as quality-of-life smells. Configurable via
# ``run_all(cdc_018_depth_threshold=N)``.
CDC_018_DEFAULT_THRESHOLD = 4


def check_cdc_018(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    depth_threshold: int = CDC_018_DEFAULT_THRESHOLD,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-018 — Cascaded synchroniser warning.

    Fires when a CDC crossing's destination-domain sync chain depth
    reaches ``depth_threshold`` (default 4) — the classic "two
    engineers each added their own 2FF sync" or "left the original
    chain in place during a refactor" smell. The chain still works
    (extra latency, slightly worse MTBF tail), so this is a quality-
    of-life check, not a functional bug.

    Severity ``warning`` — surfaces the smell without forcing a fix.
    Designs that legitimately want deeper chains (high-MTBF
    requirements) can raise the threshold or mark the chain head
    ``(* cdc_sync *)`` to suppress.

    Detection walks each crossing's dst flop through
    :func:`_sync_chain_depth`; the walker only follows pure flop→flop
    same-domain hops with a single reader (so a chain whose tail is
    used by anything else terminates correctly and doesn't trip the
    rule on legitimate fanout). Groups by ``(src_flop, dst_clock)``
    so a sliced-bus shape doesn't multi-fire.

    Under ``--greybox`` / ``--blackbox`` (rtl-buddy-cdc#405) the walk is
    :func:`_effective_sync_chain_depth`: a chain inside an abstracted
    block counts at the depth the per-module pass proved, a chain that
    runs across the boundary counts whole, and a crossing launched from a
    block's output groups under that output, as the flat run groups it
    under the flop behind it.

    Suppression:

    * Chain head marked ``(* cdc_sync *)``: user has explicitly vetted
      the chain (including its depth).
    * Depth threshold defaults to 4 — set ``depth_threshold`` higher
      for designs that intentionally run deeper chains.
    """
    if depth_threshold < 2:
        raise ValueError("CDC-018 depth_threshold must be >= 2")
    if ctx is None:
        ctx = _build_context(module, clock_spec)

    # Per-(source, dst_clock) bookkeeping: pick the deepest chain in the
    # group so we report a single, maximal finding per group. The source
    # is a flop, or an abstracted block's output (rtl-buddy-cdc#405): the
    # flops behind it are flops in a flat run. A port-sourced chain never
    # fires (its first stage is CDC-006 / CDC-011 territory).
    best: dict[tuple[str, str], tuple[int, Flop]] = {}
    for c in crossings:
        if c.dst_flop is None:
            continue
        if c.src_flop is not None:
            src_name = c.src_flop.cell.name
        elif c.src_boundary is not None:
            src_name = c.src_name
        else:
            continue
        head = c.dst_flop
        if head.cell.name in ctx.user_syncs:
            continue
        # A boundary sink stands for the block's first internal stage;
        # its proven depth is published only for a single-bit port.
        if head.cell.name not in ctx.boundary_sync_depth:
            if len(head.q) != 1 or len(head.d) != 1:
                continue
            if not isinstance(head.q[0], int) or not isinstance(head.d[0], int):
                continue
        depth = _effective_sync_chain_depth(module, head, c.dst_clock, ctx)
        if depth < depth_threshold:
            continue
        key = (src_name, c.dst_clock)
        prev = best.get(key)
        if prev is None or depth > prev[0]:
            best[key] = (depth, head)

    violations: list[Violation] = []
    for (src_name, dst_clock), (depth, head) in sorted(best.items()):
        start = head.cell.name
        if head.cell.name in ctx.boundary_sync_depth:
            start = f"abstracted block input {start}"
        violations.append(
            Violation(
                rule_id="CDC-018",
                severity="warning",
                message=(
                    f"cascaded synchroniser chain: {depth}-flop chain "
                    f"in {dst_clock} starting at {start} (source: "
                    f"{src_name}). The textbook 2FF sync is sufficient; "
                    f"every flop beyond the first 2 adds latency without "
                    f"improving metastability resolution. Common causes: "
                    f"two engineers each adding their own sync, or a "
                    f"refactor leaving the original chain in place. "
                    f"Trim the chain to 2 flops, or mark the chain head "
                    f"`(* cdc_sync *)` if the depth is intentional "
                    f"(high-MTBF designs)."
                ),
                cell_name=head.cell.name,
            )
        )
    return violations


def check_cdc_022(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,  # noqa: ARG001
    required_depth: int = 2,
    *,
    ctx: _RuleContext | None = None,  # noqa: ARG001
    sync_primitives: frozenset[str] = frozenset(),
) -> list[Violation]:
    """CDC-022 — Recognised CDC primitive with insufficient sync depth.

    The blackbox analogue of CDC-002 (issue #275). A sanctioned CDC
    macro — the ``xpm_cdc_*`` family, or a site registration via
    ``--sync-primitive`` — carries its synchroniser stage count as a
    *parameter* (``DEST_SYNC_FF``, plus ``SRC_SYNC_FF`` on
    ``xpm_cdc_handshake``), not as a flop chain the analyzer can walk.
    Once the macro is recognised as a synchroniser its crossing stops
    being reported, so without this rule a project that requires
    ``--sync-depth 3`` would silently accept every ``DEST_SYNC_FF=2``
    instance in the design. CDC-022 restores that check at the only
    place the depth is visible: the instance parameter.

    Severity ``warning`` (``--strict`` promotes to ``error``), matching
    CDC-002 — a 2-stage synchroniser is correct engineering at most
    clock rates; the finding is "shallower than *this project* asked
    for", not "broken".

    Reads only ``Cell.type`` / ``Cell.parameters``, so it fires whether
    or not a blackbox sibling module was loaded for the macro. An XPM
    instantiation that leaves the parameter at its default gets UG974's
    documented default (4) rather than being skipped; a user-registered
    primitive with no ``DEST_SYNC_FF`` override is skipped (no known
    default to assume).
    """
    violations: list[Violation] = []
    for inst_name, cell in sorted(module.cells.items()):
        if not is_sync_primitive(cell.type, sync_primitives):
            continue
        # XPM documents a 2..10 range for its depth parameters; a
        # site-registered primitive has no range we can quote.
        range_hint = " (XPM accepts 2..10)" if is_xpm_primitive(cell.type) else ""
        for param, depth in sorted(
            primitive_sync_depths(cell, sync_primitives).items()
        ):
            if depth >= required_depth:
                continue
            violations.append(
                Violation(
                    rule_id="CDC-022",
                    severity="warning",
                    message=(
                        f"synchroniser primitive `{inst_name}` "
                        f"(`{normalise_primitive_type(cell.type)}`) declares "
                        f"{param}={depth}, below the project's required "
                        f"synchroniser depth of {required_depth}. The macro's "
                        f"stage count is a parameter, not a flop chain, so "
                        f"CDC-002 cannot see it. Raise {param} on the "
                        f"instantiation{range_hint} or lower --sync-depth if "
                        f"{depth} stages are sufficient here."
                    ),
                    cell_name=inst_name,
                )
            )
    return violations


# How many sink-flop cell names a CDC-023 message quotes inline.
_CDC_023_SINK_SAMPLE = 3


def check_cdc_023(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-023 — CLK net driven by a combine of two declared clocks.

    A clock gate (``$and`` / ``$or`` …) or a clock-path transparent latch
    (``$dlatch`` / ``$_DLATCH_*``) whose legs carry **two or more
    distinct declared clocks** mixes clock domains combinationally. The
    resulting net toggles on both clocks, so it glitches, runs at no
    declared frequency, and gives every flop behind it an ambiguous
    domain.

    Issue #263 made the clock-root tracer *decline* on exactly this
    shape — better than silently asserting one leg, but the flop then
    just joined the generic ``domain_unknown`` tally with no cause
    attached. CDC-023 (issue #269) is that decline, named: it reports
    the combining **cell**, the combined **net**, and the two **clocks**
    so the user can fix or waive it instead of hunting through the
    under-resolution list.

    Findings come from :func:`~rtl_buddy_cdc.domain.find_clock_combines`,
    which attaches a recorder to the ordinary clock-root walk and
    reports whatever ``_pick_combining_root`` declined on. The rule
    therefore fires **iff** the tracer declined — one predicate, one
    traversal, no second implementation to drift out of step. In
    particular it inherits the ``clock_identity`` rules for free: a
    plain enable port is not a declared clock, and neither is the
    ``<unconstrained>`` sentinel that
    ``sdc.synthesize_unconstrained_inputs`` stamps on untyped input
    ports, so a normal ICG (clock + untyped enable port) is *not* a
    combine and never fires here. A **mux** never fires either — it
    selects one clock rather than combining them.

    Severity ``warning`` (``--strict`` → error), the deliberate choice
    for a new waivable diagnostic. Combining two clocks is nearly always
    a bug, but the shape also covers deliberate, characterised
    test/debug clock chopping and non-glitch-critical mixes, and a new
    rule id that turns a previously-clean run into a hard `error` on
    landing is the wrong default. Sites that disagree get `error`
    with ``--strict``.

    Skipped when no SDC was supplied: with no declared clocks there are
    no clock identities to combine.
    """
    if clock_spec is None:
        return []
    max_depth = ctx.max_depth if ctx is not None else 16
    # An abstracted instance's clock pins are walked as the flops behind
    # them would be when flattened (rtl-buddy-cdc#402).
    pin_sinks = ctx.boundary_clock_sinks if ctx is not None else {}
    violations: list[Violation] = []
    if ctx is not None and ctx.clock_spec is clock_spec:
        combines = ctx.clock_network_events[0]
    else:
        combines = find_clock_combines(
            module,
            max_depth=max_depth,
            extra_sinks=pin_sinks,
            **clock_spec.clock_root_inputs(),
        )
    for combine in combines:
        shown = combine.sinks[:_CDC_023_SINK_SAMPLE]
        sample = ", ".join(f"`{name}`" for name in shown)
        extra = len(combine.sinks) - len(shown)
        if extra > 0:
            sample += f", +{extra} more"
        clocks = ", ".join(combine.clocks)
        sink_noun = "flop(s)"
        if any(name in pin_sinks for name in combine.sinks):
            sink_noun = "flop(s) and abstracted-instance clock pin(s)"
        violations.append(
            Violation(
                rule_id="CDC-023",
                severity="warning",
                message=(
                    f"CLK net `{combine.net}` driven by combine of "
                    f"{{{clocks}}} at `{combine.cell}` "
                    f"(`{combine.cell_type}`) — two distinct declared clocks "
                    f"are mixed combinationally onto one clock net. The net "
                    f"toggles on both, so it glitches and runs at no declared "
                    f"frequency; the clock-root tracer declines to assign a "
                    f"domain through it, leaving the "
                    f"{len(combine.sinks)} {sink_noun} it reaches "
                    f"({sample}) domain-unknown and their crossings "
                    f"unchecked. Gate ONE clock and use the other only as a "
                    f"synchronised enable, or select between them with a "
                    f"glitchless clock mux (a mux selects and is not "
                    f"reported here). Waive CDC-023 if the combine is "
                    f"intentional and characterised."
                ),
                cell_name=combine.cell,
            )
        )
    return violations


# How many launching sources a CDC-024 message names per launch domain.
_CDC_024_SOURCE_SAMPLE = 3
# Comb-cell budget for the CDC-024 output-cone walk — the same default the
# other cone walkers (``_backward_fanin`` / ``_backward_flop_fanin``) use.
_CDC_024_CONE_DEPTH = 12


def _output_cone(
    module: Module,
    start_bits: tuple[Bit, ...],
    drivers: dict[Bit, tuple[str, str, int]],
    input_bit_port: dict[Bit, str],
    max_depth: int = _CDC_024_CONE_DEPTH,
    through: Mapping[Bit, tuple[Bit, ...]] | None = None,
) -> tuple[set[str], set[str], set[Bit]]:
    """Backward combinational cone of a top-level output (CDC-024).

    Returns ``(q_cells, input_ports, cone_bits)``: the cells whose ``Q``
    drives the cone (the launching registers), the top-level input ports
    it reaches (combinational feed-throughs), and every net bit visited —
    the region :func:`_reached_output_bits` replays forward to attribute
    the launch to individual output bits.

    Same shape as :func:`_backward_flop_fanin` (stop at a ``Q``, a port
    or a constant; expand each combinational cell once, at its shallowest
    depth) but keeps the port and bit sets that walk throws away.
    ``input_bit_port`` is a prebuilt bit→input-port index: ``Module.port_of_bit``
    is a linear scan over every port, which this walk must not repeat
    per undriven bit.

    ``through`` maps an abstracted block's output bit to the parent bits
    feeding the block's input pins that reach it combinationally
    (:attr:`BoundarySource.feedthrough`, rtl-buddy-cdc#408): the walk
    carries on through the block there, as it would through the
    flattened comb cells.
    """
    q_cells: set[str] = set()
    ports: set[str] = set()
    seen: set[Bit] = set()
    expanded: set[str] = set()
    frontier: list[Bit] = [b for b in start_bits if isinstance(b, int)]
    depth = 0
    while frontier:
        nxt: list[Bit] = []
        for bit in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            drv = drivers.get(bit)
            if drv is None:
                port = input_bit_port.get(bit)
                if port is not None:
                    ports.add(port)
                elif through and depth < max_depth:
                    nxt.extend(through.get(bit, ()))
                continue
            cell_name, pin, _idx = drv
            if pin == "Q":
                q_cells.add(cell_name)
                continue
            if depth >= max_depth or cell_name in expanded:
                continue
            expanded.add(cell_name)
            for in_pin, in_bits in module.cells[cell_name].connections.items():
                if in_pin in _OUTPUT_PINS:
                    continue
                nxt.extend(b for b in in_bits if isinstance(b, int))
        frontier = nxt
        depth += 1
    return q_cells, ports, seen


def _reached_output_bits(
    module: Module,
    seeds: list[Bit],
    cone: set[Bit],
    consumers: dict[Bit, tuple[tuple[str, str, int], ...]],
    port_bit_index: dict[Bit, list[int]],
    through_fwd: Mapping[Bit, tuple[Bit, ...]] | None = None,
) -> set[int]:
    """Indices of the output port's bits that ``seeds`` reach (CDC-024).

    A forward walk confined to ``cone`` (the backward walk's bit set, so
    it never wanders into the rest of the design), lane-aware through
    bitwise / mux-data cells exactly like the crossing walk
    (:func:`~rtl_buddy_cdc.domain._lane_targets`): a bus output whose
    upper half is launched from another domain reports those bits, not
    the whole bus. A cell whose every output is reachable from any input
    (an adder, a mux select) is expanded once, not once per input bit.
    ``through_fwd`` is the forward view of :func:`_output_cone`'s
    ``through``: a parent bit feeding an abstracted block's input pin,
    mapped to the block's output bits it reaches.
    """
    reached: set[int] = set()
    seen: set[Bit] = set()
    expanded: set[str] = set()
    frontier = [b for b in seeds if b in cone]
    while frontier:
        nxt: list[Bit] = []
        for bit in frontier:
            if bit in seen:
                continue
            seen.add(bit)
            reached.update(port_bit_index.get(bit, ()))
            if through_fwd:
                nxt.extend(
                    ob
                    for ob in through_fwd.get(bit, ())
                    if ob in cone and ob not in seen
                )
            for cell_name, pin, idx in consumers.get(bit, ()):
                cell = module.cells[cell_name]
                if cell.type == "$scopeinfo" or is_ff_cell(cell.type):
                    continue
                targets = _lane_targets(cell, pin, idx)
                if len(targets) > 1:
                    if cell_name in expanded:
                        continue
                    expanded.add(cell_name)
                nxt.extend(
                    ob
                    for ob in targets
                    if isinstance(ob, int) and ob in cone and ob not in seen
                )
        frontier = nxt
    return reached


class _OutputLaunchIndex:
    """Per-run memo of top-level output cones and launch domains (#329).

    CDC-024 (contracted outputs) and CDC-025 (uncontracted outputs) ask
    the same two questions of an output — which registers / input ports
    launch it, and in which clock domain — so the answers are computed
    once per run and shared through :attr:`_RuleContext.output_launch_memo`
    (:func:`_output_launch_index`). Mutable on purpose: it is a lazy memo,
    not data, and nothing outside the two rules sees it.

    * :meth:`cone` — :func:`_output_cone` of one output port, walked at
      most once per port per run.
    * :meth:`launch_domain` — the launching flop's domain: the rule
      context's ``domains``, which is exactly what ``find_crossings``
      sees (pin-declared generated clocks, canonical names;
      rtl-buddy-cdc#358). Only a context built for another spec falls
      back to a :func:`~rtl_buddy_cdc.domain.flop_domain_resolver` of
      this one, built on first use and memoised per flop.
    * :meth:`canonical` / :meth:`is_async` — the normalisation and the
      async predicate ``filter_async`` applies to a crossing, so "is this
      output asynchronous?" has one answer across the tool.
    """

    def __init__(self, module: Module, clock_spec: ClockSpec, ctx: _RuleContext):
        self.module = module
        self.clock_spec = clock_spec
        self.ctx = ctx
        # Bit → input-port index: ``Module.port_of_bit`` is a linear scan
        # over every port, which the cone walk must not repeat per bit.
        self.input_bit_port: dict[Bit, str] = {}
        for p in module.ports.values():
            if p.direction == "input":
                for b in p.bits:
                    if isinstance(b, int):
                        self.input_bit_port.setdefault(b, p.name)
        self.flop_by_name: dict[str, Flop] = {f.cell.name: f for f in ctx.flops}
        # Combinational paths through abstracted blocks (rtl-buddy-cdc#408).
        self.through: dict[Bit, tuple[Bit, ...]] = {}
        fwd: dict[Bit, list[Bit]] = defaultdict(list)
        for b, src in ctx.boundary_sources.items():
            if src.feedthrough:
                self.through[b] = src.feedthrough
                for fb in src.feedthrough:
                    fwd[fb].append(b)
        self.through_fwd: dict[Bit, tuple[Bit, ...]] = {
            b: tuple(v) for b, v in fwd.items()
        }
        self._cones: dict[
            tuple[str, tuple[int, ...] | None], tuple[set[str], set[str], set[Bit]]
        ] = {}
        self._domain_of: dict[str, str | None] = {}
        self._resolve: Callable[[Flop], str | None] | None = None
        self.typing = _port_typing(ctx, module, clock_spec)

    def cone(
        self, port_name: str, positions: tuple[int, ...] | None = None
    ) -> tuple[set[str], set[str], set[Bit]]:
        """``(q_cells, input_ports, cone_bits)`` of output ``port_name`` —
        of its bits at ``positions`` only, when given (a port typed bit by
        bit, rtl-buddy-cdc#394)."""
        key = (port_name, positions)
        hit = self._cones.get(key)
        if hit is None:
            bits = self.module.ports[port_name].bits
            if positions is not None:
                bits = tuple(bits[p] for p in positions)
            hit = _output_cone(
                self.module,
                bits,
                self.ctx.bit_drivers,
                self.input_bit_port,
                through=self.through,
            )
            self._cones[key] = hit
        return hit

    def input_launchers(
        self, in_ports: Iterable[str], cone: set[Bit]
    ) -> list[tuple[str, str, list[Bit]]]:
        """``(clock, label, seed bits)`` for each typed input port in
        ``in_ports`` that feeds ``cone`` — per clock group on a port typed
        bit by bit (rtl-buddy-cdc#394), restricted to the bits in the cone.
        Untyped and ``<unconstrained>`` bits launch nothing here."""
        out: list[tuple[str, str, list[Bit]]] = []
        for name in sorted(in_ports):
            port = self.module.ports[name]
            for typed, positions in _reached_port_groups(self.typing, port, cone):
                if typed is None or typed == UNCONSTRAINED_SENTINEL:
                    continue
                sel = range(len(port.bits)) if positions is None else positions
                seeds = [port.bits[i] for i in sel if isinstance(port.bits[i], int)]
                out.append((typed, self.typing.label(name, positions), seeds))
        return out

    def launch_domain(self, f: Flop) -> str | None:
        name = f.cell.name
        if self.ctx.clock_spec is self.clock_spec and self.ctx.module is self.module:
            return self.ctx.domains.get(name)
        if name not in self._domain_of:
            if self._resolve is None:
                self._resolve = flop_domain_resolver(
                    self.module,
                    max_depth=self.ctx.max_depth,
                    drivers={
                        b: (c, p) for b, (c, p, _i) in self.ctx.bit_drivers.items()
                    },
                    **self.clock_spec.clock_root_inputs(),
                )
            self._domain_of[name] = self._resolve(f)
        return self._domain_of[name]

    def canonical(self, clock: str) -> str:
        # The normalisation ``filter_async`` applies to both ends of a
        # crossing.
        return self.clock_spec.clock_for_port(clock) or clock

    def is_async(self, a: str, b: str) -> bool:
        if self.clock_spec.is_unreachable_crossing(a, b):
            return False
        return self.clock_spec.are_async(a, b)


def _output_launch_index(
    module: Module, clock_spec: ClockSpec, ctx: _RuleContext
) -> _OutputLaunchIndex:
    """The run's shared :class:`_OutputLaunchIndex`, built on first use."""
    idx = ctx.output_launch_memo.get(id(clock_spec))
    if idx is None or idx.clock_spec is not clock_spec or idx.module is not module:
        idx = _OutputLaunchIndex(module, clock_spec, ctx)
        ctx.output_launch_memo[id(clock_spec)] = idx
    return idx


def _assumed_stubs(cone: set[Bit], ctx: _RuleContext) -> list[BoundarySource]:
    """The bodyless-stub outputs in ``cone`` the walk went through on
    their undeclared paths (:attr:`BoundarySource.assumed_feedthrough`)
    — only in :func:`_stub_assumptions`' replay, which puts those paths
    into ``feedthrough`` (rtl-buddy-cdc#411)."""
    stubs: dict[str, BoundarySource] = {}
    for b in cone:
        src = ctx.boundary_sources.get(b)
        if (
            src is not None
            and src.assumed_feedthrough
            and src.label not in stubs
            and any(fb in cone for fb in src.assumed_feedthrough)
            and any(fb in src.feedthrough for fb in src.assumed_feedthrough)
        ):
            stubs[src.label] = src
    return [stubs[k] for k in sorted(stubs)]


def _assumed_stub_note(cone: set[Bit], ctx: _RuleContext) -> str:
    """The note a CDC-024 / CDC-025 finding carries when its cone runs
    through a bodyless stub on undeclared paths (rtl-buddy-cdc#411)."""
    stubs = _assumed_stubs(cone, ctx)
    if not stubs:
        return ""
    labels = ", ".join(f"`{src.label}`" for src in stubs)
    first = stubs[0]
    port = first.label.rpartition(".")[2]
    return (
        f" This reads {labels} as reached combinationally from every data "
        f"input of the bodyless stub, which declares nothing about its "
        f"paths: declare them next to the stub "
        f"(`// rbcdc: stub {first.stub}.{port} feedthrough=<inputs>` or "
        f"`feedthrough=none` for a registered output; `{first.stub}.*` for "
        f"every output), or analyse it with --greybox."
    )


def check_cdc_024(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-024 — Top-level output launched asynchronously to its output contract.

    ``set_output_delay -clock C [get_ports o]`` says that whatever sits
    outside this design captures ``o`` on ``C``. The crossing model has
    no sink for that capture — :func:`~rtl_buddy_cdc.domain.find_crossings`
    walks typed *input* ports and lands only on flop ``D`` pins — so an
    output launched from a domain the SDC declares asynchronous to ``C``
    was invisible (issue #323). CDC-024 checks the contract directly
    rather than inventing a synthetic sink flop: a fake ``Crossing``
    would reach every crossing-consuming rule (CDC-001's sync-chain walk,
    CDC-004's bus check, …), and none of them is meaningful for a capture
    that happens outside the netlist.

    For each top-level **output** port with a ``set_output_delay -clock``
    typing, walk its combinational cone backward to the registers
    (and typed input ports, for a feed-through) that launch it, resolve
    each launcher's domain exactly as the crossing walk would
    (:func:`~rtl_buddy_cdc.domain.flop_domain_resolver` — pin-declared
    generated clocks and canonical clock names included), and fire when
    a launch domain is asynchronous to ``C`` by the same predicate
    :func:`~rtl_buddy_cdc.domain.filter_async` applies: not in different
    exclusive groups, and :meth:`ClockSpec.are_async`. So a *related*
    contract — the same clock, a generated clock of it, a clock the SDC
    never declared asynchronous — is silent, however different the
    names; only an explicit ``set_clock_groups -asynchronous`` /
    ``set_false_path`` relation fires.

    One finding per output port: a bus is reported once, naming every
    asynchronous launch domain with a sample of its launching registers
    and how many of the port's bits they reach. Outputs with no
    ``set_output_delay`` are not checked here (no contract; see
    :func:`check_cdc_025`), and
    launchers whose domain did not resolve are skipped — they are already
    counted in ``summary.domain_unknown``.

    Severity ``warning`` (``--strict`` → error): an asynchronous output
    is a legitimate design choice whenever the *receiving* design
    synchronises it, which this analysis cannot see. The finding is the
    record of that obligation; the way to accept it is an ordinary
    waiver (``waive CDC-024 <port> <reason>`` or an in-RTL
    ``// rbcdc: disable-rule CDC-024`` on the driving logic), which keeps
    the finding — message included — in the report's suppressed list.

    ``cell_name`` anchors on the cell that drives the lowest affected
    output bit (the launching register itself for a registered output),
    so the source location points at where the output gets its value.

    Inert in the compositional per-module pass: that pass drops port
    typings (see :func:`~rtl_buddy_cdc.compositional.derive_sub_spec`),
    so a subtree pin never carries an output contract.
    """
    if clock_spec is None:
        return []
    typing = clock_spec.port_typing(module)
    # (port, receiving clock, positions): a port typed bit by bit
    # (rtl-buddy-cdc#394) carries one contract per clock its bits name,
    # each over those bits only; ``None`` positions = the whole port.
    contracts: list[tuple[str, str, tuple[int, ...] | None]] = []
    for port in sorted(module.ports.values(), key=lambda p: p.name):
        if port.direction != "output":
            continue
        for capture, positions in typing.groups(port.name):
            if capture is None or capture == UNCONSTRAINED_SENTINEL:
                continue
            contracts.append((port.name, capture, positions))
    if not contracts:
        return []
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    # Shared with CDC-025 and built only for designs that declare an
    # output contract (or have outputs CDC-025 checks) at all.
    idx = _output_launch_index(module, clock_spec, ctx)
    canonical = idx.canonical
    is_async = idx.is_async

    violations: list[Violation] = []
    for port_name, capture, positions in contracts:
        port = module.ports[port_name]
        label = typing.label(port_name, positions)
        cap = canonical(capture)
        q_cells, in_ports, cone = idx.cone(port_name, positions)
        note = _assumed_stub_note(cone, ctx)
        by_domain: dict[str, list[str]] = defaultdict(list)
        seeds: list[Bit] = []
        first_flop: str | None = None
        for name in sorted(q_cells):
            f = idx.flop_by_name.get(name)
            if f is None:
                continue  # a latch / vendor Q: not a recognised register
            dom = idx.launch_domain(f)
            if dom is None:
                continue
            launch = canonical(dom)
            if not is_async(launch, cap):
                continue
            by_domain[launch].append(f"flop `{name}`")
            seeds.extend(b for b in f.q if isinstance(b, int))
            if first_flop is None:
                first_flop = name
        for typed, in_label, in_seeds in idx.input_launchers(in_ports, cone):
            launch = canonical(typed)
            if not is_async(launch, cap):
                continue
            by_domain[launch].append(f"input `{in_label}`")
            seeds.extend(in_seeds)
        # An abstracted block's output pin in the cone launches in the
        # clock the block drives it in (rtl-buddy-cdc#405).
        named: set[str] = set()
        for b in sorted(b for b in cone if b in ctx.boundary_sources):
            src = ctx.boundary_sources[b]
            if src.clock is None:
                continue
            launch = canonical(src.clock)
            if not is_async(launch, cap):
                continue
            if src.label not in named:
                named.add(src.label)
                by_domain[launch].append(f"abstracted block output `{src.label}`")
            seeds.append(b)
            if first_flop is None:
                first_flop = src.label.rpartition(".")[0]
        if not by_domain:
            continue

        port_bit_index: dict[Bit, list[int]] = defaultdict(list)
        for i, b in enumerate(port.bits):
            if isinstance(b, int) and (positions is None or i in positions):
                port_bit_index[b].append(i)
        reached = _reached_output_bits(
            module, seeds, cone, ctx.bit_consumers, port_bit_index, idx.through_fwd
        )
        width = len(port.bits)
        bits_desc = (
            f" ({len(reached)} of {width} bits)" if width > 1 and reached else ""
        )

        anchor = first_flop
        if reached:
            drv = ctx.bit_drivers.get(port.bits[min(reached)])
            if drv is not None:
                anchor = drv[0]

        launch_descs: list[str] = []
        for dom in sorted(by_domain):
            sources = by_domain[dom]
            shown = ", ".join(sources[:_CDC_024_SOURCE_SAMPLE])
            extra = len(sources) - _CDC_024_SOURCE_SAMPLE
            if extra > 0:
                shown += f", +{extra} more"
            launch_descs.append(f"{dom} ({shown})")
        domains = ", ".join(sorted(by_domain))
        violations.append(
            Violation(
                rule_id="CDC-024",
                severity="warning",
                message=(
                    f"top-level output `{label}`{bits_desc} is launched from "
                    f"{'; '.join(launch_descs)} but its set_output_delay contract "
                    f"names receiving clock {capture}, which the SDC declares "
                    f"asynchronous to {domains}. The capture happens outside this "
                    f"design, so no synchroniser here can protect it: the "
                    f"receiving design must synchronise this output (2FF, "
                    f"handshake or async FIFO), or re-register it in a clock "
                    f"related to {capture}. If the asynchronous output is "
                    f"intentional, waive CDC-024 for `{label}` with a reason "
                    f"naming the receiver's synchroniser — the waived finding "
                    f"stays in the report as that obligation. If {capture} is "
                    f"the wrong clock, fix the set_output_delay -clock."
                )
                + note,
                cell_name=anchor,
            )
        )
    return violations


def _describe_launchers(by_domain: dict[str, list[str]]) -> str:
    """``clk_a (flop `x`, flop `y`, +2 more) and clk_b (input `p`)``."""
    parts: list[str] = []
    for dom in sorted(by_domain):
        sources = by_domain[dom]
        shown = ", ".join(sources[:_CDC_024_SOURCE_SAMPLE])
        extra = len(sources) - _CDC_024_SOURCE_SAMPLE
        if extra > 0:
            shown += f", +{extra} more"
        parts.append(f"{dom} ({shown})")
    if len(parts) <= 2:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def check_cdc_025(
    module: Module,
    crossings: list[Crossing],  # noqa: ARG001
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
    single_domain: bool | None = None,
) -> list[Violation]:
    """CDC-025 — Top-level output with no ``set_output_delay`` contract.

    The output-side mirror of CDC-011 (issue #329). CDC-024 checks an
    output's ``set_output_delay -clock`` contract against the domains that
    launch it; an output with **no** contract has nothing to check and was
    silently skipped. CDC-025 reports those outputs when they are driven
    from clocked logic, naming the port and its launch domain(s). The cone
    walk, launch-domain resolution and async predicate are CDC-024's,
    shared per run through :func:`_output_launch_index`.

    Two shapes, mirroring CDC-011's one-domain / multi-domain split:

    * **error, always on** — some output bit is a combinational function
      of launches from two or more *mutually asynchronous* domains (by the
      predicate CDC-024 and ``filter_async`` use). A boundary signal that
      mixes asynchronous domains has no single clock any receiver can
      capture it on and can glitch whenever either side switches, so no
      ``set_output_delay`` makes it correct. The merge is judged **per
      bit** (lane-aware forward replay, :func:`_reached_output_bits`): a
      bus whose low half is launched from ``clk_a`` and high half from
      ``clk_b`` merges nothing and is not escalated.
    * **warning, self-calibrating** — every launch is in one domain (or a
      bus's domains never meet on a bit). This is a constraints-
      completeness gap, not a bug, and every design has such outputs, so it
      fires only when the SDC already gives *some* top-level output of this
      module a ``set_output_delay -clock`` — the user has started typing
      outputs, so a missing one is likely an omission. ``single_domain``
      overrides that gate (``True`` always / ``False`` never); the CLI
      leaves it at ``None``.

    One finding per output port (a bus is one finding). Not checked:

    * outputs with a ``set_output_delay -clock`` contract — CDC-024's;
    * clock outputs: a port the SDC declares a clock on (``create_clock`` /
      ``create_generated_clock`` targeting it), an output whose cone
      reaches a declared clock input port (forwarded or gated clock), or
      one whose net is a flop ``CLK`` or is driven by a cell of the
      clock-distribution network (:func:`_clock_network_cells` — e.g. a
      divider register that also clocks internal flops);
    * outputs with no recognised register launching them: constant-driven
      (a register whose ``D`` is all constant counts as a constant),
      undriven, driven from a blackbox boundary pin or a latch, and pure
      combinational feed-throughs of input ports — those are launched
      outside this design, and the input's own typing (CDC-011) is the
      right place to declare their domain. A typed input that *does* meet
      a register in the cone counts as a launcher in its
      ``set_input_delay`` clock, exactly as CDC-024 counts it;
    * launchers whose domain did not resolve (counted in
      ``summary.domain_unknown``) or resolved to the ``<unconstrained>``
      sentinel of an undeclared clock port (CDC-021's finding).

    Intentional cases use the ordinary waiver mechanism — ``waive CDC-025
    <port> <reason>`` or ``// rbcdc: disable-rule CDC-025`` on the driving
    logic — which keeps the finding visible as suppressed. ``cell_name``
    anchors on the cell driving the lowest affected output bit, as for
    CDC-024.
    """
    if clock_spec is None:
        return []
    outputs = sorted(
        (p for p in module.ports.values() if p.direction == "output"),
        key=lambda p: p.name,
    )

    typing = clock_spec.port_typing(module)
    # (port, uncontracted positions): ``None`` = the whole port. A port
    # typed bit by bit (rtl-buddy-cdc#394) is checked on its bits that
    # carry no contract, and counts as an output with contracts.
    candidates: list[tuple[Port, tuple[int, ...] | None]] = []
    has_contracts = False
    for p in outputs:
        free: list[int] = []
        whole_free = False
        for clk, positions in typing.groups(p.name):
            if clk is not None and clk != UNCONSTRAINED_SENTINEL:
                has_contracts = True
            elif positions is None:
                whole_free = True
            else:
                free.extend(positions)
        if whole_free:
            candidates.append((p, None))
        elif free:
            candidates.append((p, tuple(sorted(free))))
    if not candidates:
        return []
    if single_domain is None:
        single_domain = has_contracts
    if not single_domain and not (
        clock_spec.async_groups or clock_spec.false_path_pairs
    ):
        # Only the escalated shape is live, and it needs two clocks the
        # SDC declares asynchronous: nothing to do.
        return []
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    idx = _output_launch_index(module, clock_spec, ctx)

    clock_ports = {pn for clk in clock_spec.clocks.values() for pn in clk.ports}
    clock_net: tuple[frozenset[str], set[Bit]] | None = None

    def on_clock_network(bits: Iterable[Bit]) -> bool:
        nonlocal clock_net
        if clock_net is None:
            clock_net = (
                ctx.clock_network_cells,
                {f.clk for f in ctx.flops if isinstance(f.clk, int)}
                # An abstracted instance's clock pins (rtl-buddy-cdc#402).
                | set(ctx.boundary_clock_sinks.values()),
            )
        cells, clk_bits = clock_net
        for b in bits:
            if not isinstance(b, int):
                continue
            if b in clk_bits:
                return True
            drv = ctx.bit_drivers.get(b)
            if drv is not None and drv[0] in cells:
                return True
        return False

    violations: list[Violation] = []
    for port, positions in candidates:
        if port.name in clock_ports:
            continue
        label = typing.label(port.name, positions)
        out_bits = (
            port.bits if positions is None else tuple(port.bits[i] for i in positions)
        )
        q_cells, in_ports, cone = idx.cone(port.name, positions)
        note = _assumed_stub_note(cone, ctx)
        bnd_bits = (
            sorted(b for b in cone if b in ctx.boundary_sources)
            if ctx.boundary_sources
            else []
        )
        if (not q_cells and not bnd_bits) or in_ports & clock_ports:
            continue
        by_domain: dict[str, list[str]] = defaultdict(list)
        seeds: dict[str, list[Bit]] = defaultdict(list)
        for name in sorted(q_cells):
            f = idx.flop_by_name.get(name)
            if f is None:
                continue  # a latch / vendor Q: not a recognised register
            if not any(isinstance(b, int) for b in f.d):
                # A register loading a constant never launches data — it
                # is the constant-driven case. (Yosys's opt folds such a
                # flop away; slang keeps it, so honouring it here would
                # make the two frontends disagree.)
                continue
            dom = idx.launch_domain(f)
            if dom is None or dom == UNCONSTRAINED_SENTINEL:
                continue
            launch = idx.canonical(dom)
            by_domain[launch].append(f"flop `{name}`")
            seeds[launch].extend(b for b in f.q if isinstance(b, int))
        # An abstracted block's output pin launches in the clock the block
        # drives it in, as the register behind it would flat (CDC-024's
        # reading; rtl-buddy-cdc#408).
        named: set[str] = set()
        for b in bnd_bits:
            src = ctx.boundary_sources[b]
            if src.clock is None or src.clock == UNCONSTRAINED_SENTINEL:
                continue
            launch = idx.canonical(src.clock)
            if src.label not in named:
                named.add(src.label)
                by_domain[launch].append(f"abstracted block output `{src.label}`")
            seeds[launch].append(b)
        if not by_domain:
            continue  # no register with a resolved domain launches it
        for typed, in_label, in_seeds in idx.input_launchers(in_ports, cone):
            launch = idx.canonical(typed)
            by_domain[launch].append(f"input `{in_label}`")
            seeds[launch].extend(in_seeds)
        if on_clock_network(out_bits):
            continue

        domains = sorted(by_domain)
        async_pairs = [
            (a, b)
            for i, a in enumerate(domains)
            for b in domains[i + 1 :]
            if idx.is_async(a, b)
        ]
        if not async_pairs and not single_domain:
            continue

        port_bit_index: dict[Bit, list[int]] = defaultdict(list)
        for i, b in enumerate(port.bits):
            if isinstance(b, int) and (positions is None or i in positions):
                port_bit_index[b].append(i)

        def reach(dom_seeds: list[Bit]) -> set[int]:
            return _reached_output_bits(
                module,
                dom_seeds,
                cone,
                ctx.bit_consumers,
                port_bit_index,
                idx.through_fwd,
            )

        merged: set[int] = set()
        merged_domains: set[str] = set()
        if async_pairs:
            reached_by = {d: reach(seeds[d]) for d in domains}
            for a, b in async_pairs:
                both = reached_by[a] & reached_by[b]
                if both:
                    merged |= both
                    merged_domains |= {a, b}
            reached = set().union(*reached_by.values())
        else:
            reached = reach([b for d in domains for b in seeds[d]])
        if not merged and not single_domain:
            continue

        width = len(port.bits)
        shown_bits = merged or reached
        bits_desc = (
            f" ({len(shown_bits)} of {width} bits)" if width > 1 and shown_bits else ""
        )
        anchor: str | None = None
        if shown_bits:
            first_bit = port.bits[min(shown_bits)]
            drv = ctx.bit_drivers.get(first_bit)
            if drv is not None:
                anchor = drv[0]
            elif first_bit in ctx.boundary_sources:
                anchor = ctx.boundary_sources[first_bit].label.rpartition(".")[0]
        if anchor is None:
            anchor = (
                min(q_cells)
                if q_cells
                else ctx.boundary_sources[bnd_bits[0]].label.rpartition(".")[0]
            )

        if merged:
            launch_desc = _describe_launchers({d: by_domain[d] for d in merged_domains})
            violations.append(
                Violation(
                    rule_id="CDC-025",
                    severity="error",
                    message=(
                        f"top-level output `{label}`{bits_desc} combinationally "
                        f"merges launches from {launch_desc}, which the SDC "
                        f"declares mutually asynchronous, and has no "
                        f"set_output_delay -clock contract. A boundary signal "
                        f"mixing asynchronous domains has no single clock any "
                        f"receiver can capture it on and can glitch whenever "
                        f"either side switches, so no output constraint makes it "
                        f"safe: synchronise every source into one domain and "
                        f"re-register the output there. If the receiver is known "
                        f"to tolerate it, waive CDC-025 for `{label}` with "
                        f"that reason."
                    )
                    + note,
                    cell_name=anchor,
                )
            )
            continue

        launch_desc = _describe_launchers(by_domain)
        if not async_pairs:
            hint = (
                f"add `set_output_delay -clock {_tcl_word(domains[0])} "
                f"{SDC_HINT_DELAY} [get_ports {_sdc_port_word(label)}]`, with "
                f"-clock naming the clock the receiver captures it on "
                f"(typically {' or '.join(domains)}, or a virtual clock "
                f"related to it) and the {SDC_HINT_DELAY} delay a placeholder "
                f"for its real external output delay"
            )
        else:
            hint = (
                "its bits are launched from different domains (no bit "
                "merges them), so one set_output_delay cannot describe the "
                "whole port: split it per domain and type each part"
            )
        omission = (
            "Other outputs in this SDC do carry contracts, so this one is "
            "likely an omission: "
            if has_contracts
            else ""
        )
        advice = omission + hint if omission else hint[0].upper() + hint[1:]
        violations.append(
            Violation(
                rule_id="CDC-025",
                severity="warning",
                message=(
                    f"top-level output `{label}`{bits_desc} is launched from "
                    f"{launch_desc} but has no set_output_delay -clock contract, "
                    f"so the clock its receiver captures it on is undeclared "
                    f"and CDC-024 cannot check it. {advice}. If it is "
                    f"intentionally unconstrained (a quasi-static status or "
                    f"debug output), waive CDC-025 for `{label}`."
                )
                + note,
                cell_name=anchor,
            )
        )
    return violations


# --- memory crossings (CDC-026, issue #326) ---------------------------------


@dataclass(frozen=True)
class MemoryCrossing:
    """The storage path of one inferred memory between two clock domains.

    One record per (memory, read port, read clock, write clock) whose
    clocks differ: words written on ``write_clock`` through
    ``write_ports`` are read on ``read_clock`` through ``read_port``.
    ``read_cell`` is the cell carrying the read port; its ``src`` is
    where a finding points.

    ``control`` holds the crossings from ``write_clock`` into
    ``read_clock`` whose destination flop lies in the read port's
    **control cone** — the read-clock-domain logic its address and
    enable are computed from (:func:`_memory_control_cone`). In the
    async-FIFO shape that is the write pointer's synchroniser feeding
    the empty flag that gates the read pointer. An empty tuple means
    nothing written on ``write_clock`` influences when or where the port
    reads — CDC-026's finding.
    """

    memory: str
    write_clock: str
    read_clock: str
    write_ports: tuple[str, ...]
    read_port: str
    read_cell: str
    async_per_sdc: bool
    control: tuple[Crossing, ...]


# Flop pins the control-cone walk steps back through: data and load
# enable carry the read pointer's next value and its "advance" decision.
# Reset pins are deliberately not followed — a reset synchronised from
# the write domain is not a read/write handshake.
_MEMORY_CONE_FLOP_PINS: frozenset[str] = frozenset({"D", "EN", "E"})


def _memory_control_cone(
    module: Module,
    start: tuple[Bit, ...],
    read_clock: str,
    flop_clock: Callable[[str], str | None],
    ctx: _RuleContext,
) -> set[str]:
    """Flops in the transitive fanin of a read port's address + enable
    (``start``, its live bits),
    walking back through combinational cells and through flops clocked
    on ``read_clock`` (their ``D`` / enable) — but not through flops of
    any other domain, which are recorded and left as leaves.

    The read pointer, the empty flag it is gated by and the synchroniser
    stages feeding that flag are all ``read_clock`` flops, so the walk
    reaches the synchroniser's first stage — the destination of the
    pointer crossing. Each cell is expanded once, whichever of its output
    bits the walk reaches first, since every bit pushes the same inputs:
    linear in the read-domain control logic, independent of the memory's
    size and of the cells' widths.
    """
    cone: set[str] = set()
    seen: set[Bit] = set()
    expanded: set[str] = set()
    stack: list[Bit] = list(start)
    while stack:
        bit = stack.pop()
        if bit in seen:
            continue
        seen.add(bit)
        drv = ctx.bit_drivers.get(bit)
        if drv is None or drv[0] in expanded:
            continue
        expanded.add(drv[0])
        cell = module.cells[drv[0]]
        follow: frozenset[str] | None = None
        if is_ff_cell(cell.type):
            cone.add(cell.name)
            if flop_clock(cell.name) != read_clock:
                continue
            follow = _MEMORY_CONE_FLOP_PINS
        for pin, bits in cell.connections.items():
            if pin in _OUTPUT_PINS or pin == "CLK":
                continue
            if follow is not None and pin not in follow:
                continue
            stack.extend(b for b in bits if isinstance(b, int))
    return cone


def _memory_read_domains(
    module: Module,
    port: MemPort,
    clock_of: Callable[[Bit], str | None],
    flop_clock: Callable[[str], str | None],
    clock_spec: ClockSpec | None,
    ctx: _RuleContext,
) -> set[str]:
    """The clock domain(s) a read port's data is read in.

    A clocked port reads on its own ``CLK``. An asynchronous port reads
    in whatever domain registers its data: the flops its read data
    reaches through combinational logic. When the data reaches no flop
    (a FWFT FIFO's ``assign rdata = mem[raddr]`` straight to an output
    port), the port is read in the domain its address is computed in —
    the flops and SDC-typed input ports that drive it.
    """
    if port.clocked:
        clock = clock_of(port.clk)
        return {clock} if clock is not None else set()
    data = tuple(b for b in port.data if isinstance(b, int))
    return _async_read_domains(
        module, data, port.control_bits, flop_clock, clock_spec, ctx
    )


def _async_read_domains(
    module: Module,
    data: tuple[Bit, ...],
    control: tuple[Bit, ...],
    flop_clock: Callable[[str], str | None],
    clock_spec: ClockSpec | None,
    ctx: _RuleContext,
) -> set[str]:
    """The read domain(s) of an asynchronous read whose data bits are
    ``data`` and address + enable bits ``control``: the domains of the
    flops the data reaches through comb logic, else of the flops and
    typed input ports the address is computed from."""
    captured = _forward_reachable_flops(module, data, ctx.bit_consumers)
    domains = {c for name in captured if (c := flop_clock(name)) is not None}
    if domains:
        return domains
    reached: set[Bit] = set()
    flops, ports = _backward_fanin(module, control, ctx.bit_drivers, port_bits=reached)
    domains = {c for name in flops if (c := flop_clock(name)) is not None}
    if clock_spec is None:
        return domains
    # Per bit on a port typed bit by bit (rtl-buddy-cdc#394): only the
    # bits that reach the address / enable count.
    typing = _port_typing(ctx, module, clock_spec)
    for p in ports:
        for typed, _positions in _reached_port_groups(typing, module.ports[p], reached):
            if typed is not None and typed != UNCONSTRAINED_SENTINEL:
                domains.add(typed)
    return domains


def memory_clock_views(
    module: Module, clock_spec: ClockSpec | None, ctx: _RuleContext
) -> tuple[Callable[[Bit], str | None], Callable[[str], str | None]]:
    """``(clock_of, flop_clock)``: a bit's clock root and a flop's clock,
    resolved by :func:`~rtl_buddy_cdc.domain.bit_clock_resolver` with the
    SDC's clock inputs — the view the crossing walk assigns domains
    with, so memory-port clocks and crossing clocks agree."""
    if clock_spec is not None:
        clock_of = bit_clock_resolver(
            module, max_depth=ctx.max_depth, **clock_spec.clock_root_inputs()
        )
    else:
        clock_of = bit_clock_resolver(module, max_depth=ctx.max_depth)
    flops_by_name = {f.cell.name: f for f in ctx.flops}

    def flop_clock(name: str) -> str | None:
        f = flops_by_name.get(name)
        return clock_of(f.clk) if f is not None else None

    return clock_of, flop_clock


def memory_crossings(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None,
    ctx: _RuleContext | None = None,
) -> list[MemoryCrossing]:
    """Every write-clock → read-clock storage path of every inferred
    memory, with the control crossings that gate it (issue #326).

    ``crossings`` is the list the rule pack runs on; only those from the
    write clock into the read clock whose destination is in the read
    port's control cone become ``control``. Port clocks are resolved by
    :func:`~rtl_buddy_cdc.domain.bit_clock_resolver` with the SDC's
    generated-clock pins and canonical names — the same view the
    crossing walk assigns domains with — so the clock names here and on
    the crossings agree.

    Returns ``[]`` without touching the netlist further when the design
    has no memory cells. A memory whose write and read clocks are all
    the same produces no record. Ports whose clock does not resolve are
    left out, like a domain-unknown flop. Without an SDC (``clock_spec``
    None — the domain map of a no-SDC run) clocks are raw root names and
    no record is ``async_per_sdc``.
    """
    memories = find_memories(module)
    if not memories:
        return []
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    clock_of, flop_clock = memory_clock_views(module, clock_spec, ctx)

    by_pair: dict[tuple[str, str], list[Crossing]] = defaultdict(list)
    for c in crossings:
        by_pair[(c.src_clock, c.dst_clock)].append(c)

    out: list[MemoryCrossing] = []
    for mem in memories:
        writers: dict[str, list[str]] = {}
        for wp in mem.write_ports:
            if not wp.clocked:
                continue
            w = clock_of(wp.clk)
            if w is not None:
                writers.setdefault(w, []).append(wp.endpoint)
        if not writers:
            continue
        for rp in mem.read_ports:
            read_domains = _memory_read_domains(
                module, rp, clock_of, flop_clock, clock_spec, ctx
            )
            for r in sorted(read_domains):
                foreign = [w for w in sorted(writers) if w != r]
                if not foreign:
                    continue
                cone = _memory_control_cone(module, rp.control_bits, r, flop_clock, ctx)
                for w in foreign:
                    out.append(
                        MemoryCrossing(
                            memory=mem.memid,
                            write_clock=w,
                            read_clock=r,
                            write_ports=tuple(writers[w]),
                            read_port=rp.endpoint,
                            read_cell=rp.cell,
                            async_per_sdc=(
                                clock_spec is not None
                                and not clock_spec.is_unreachable_crossing(w, r)
                                and clock_spec.are_async(w, r)
                            ),
                            control=tuple(
                                c
                                for c in by_pair.get((w, r), ())
                                if c.dst_flop.cell.name in cone
                            ),
                        )
                    )
    return out


def boundary_memory_crossings(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None,
    ctx: _RuleContext,
) -> list[MemoryCrossing]:
    """:func:`memory_crossings` for the memories inside abstracted blocks
    whose asynchronous read data leaves through an output pin and whose
    read domain only the parent can place (rtl-buddy-cdc#411).

    The flat reading, split at the pin: the read clock is the domain of
    the parent registers the output pins' data reaches (else of the
    registers and typed ports the address pins are driven from), and the
    control cone runs back from the parent nets on the address pins
    (:func:`_memory_control_cone`). Every record is anchored on the
    instance (``read_cell``), which is where a finding points.
    """
    data_of: dict[tuple[str, str], list[Bit]] = defaultdict(list)
    reads: dict[tuple[str, str], BoundaryMemRead] = {}
    for b, src in ctx.boundary_sources.items():
        for mr in src.mem_reads:
            key = (mr.memory, mr.read_port)
            reads[key] = mr
            data_of[key].append(b)
    if not reads:
        return []
    _clock_of, flop_clock = memory_clock_views(module, clock_spec, ctx)
    by_pair: dict[tuple[str, str], list[Crossing]] = defaultdict(list)
    for c in crossings:
        by_pair[(c.src_clock, c.dst_clock)].append(c)
    out: list[MemoryCrossing] = []
    for key in sorted(reads):
        mr = reads[key]
        data = tuple(sorted(set(data_of[key]), key=str))
        captured = _forward_reachable_flops(module, data, ctx.bit_consumers)
        read_domains = {k for n in captured if (k := flop_clock(n)) is not None}
        if not read_domains:
            read_domains = set(mr.read_clocks) | _async_read_domains(
                module, data, mr.addr_bits, flop_clock, clock_spec, ctx
            )
        inst = mr.instance
        for r in sorted(read_domains):
            if r in mr.read_clocks:
                continue  # placed by the body's address registers: judged there
            foreign = [w for w in mr.write_clocks if w != r]
            if not foreign:
                continue
            cone = _memory_control_cone(module, mr.addr_bits, r, flop_clock, ctx)
            for w in foreign:
                out.append(
                    MemoryCrossing(
                        memory=mr.memory,
                        write_clock=w,
                        read_clock=r,
                        write_ports=(),
                        read_port=mr.read_port,
                        read_cell=inst,
                        async_per_sdc=(
                            clock_spec is not None
                            and not clock_spec.is_unreachable_crossing(w, r)
                            and clock_spec.are_async(w, r)
                        ),
                        control=tuple(
                            c
                            for c in by_pair.get((w, r), ())
                            if c.dst_flop.cell.name in cone
                        ),
                    )
                )
    return out


def cdc_026_groups(
    records: list[MemoryCrossing],
) -> dict[tuple[str, str], list[MemoryCrossing]]:
    """The memory crossings CDC-026 reports, one group per (memory, read
    clock): asynchronous per the SDC and with no control crossing. Each
    group is one finding anchored on its first record's read cell."""
    groups: dict[tuple[str, str], list[MemoryCrossing]] = {}
    for mc in records:
        if mc.async_per_sdc and not mc.control:
            groups.setdefault((mc.memory, mc.read_clock), []).append(mc)
    return groups


def check_cdc_026(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    *,
    ctx: _RuleContext | None = None,
) -> list[Violation]:
    """CDC-026 — dual-clock memory read with no synchronised control.

    An inferred memory written on one clock and read on an asynchronous
    one is a crossing through the storage array that no flop-level rule
    sees. It is safe only when *when and where* the read side reads is
    decided from information that crossed from the write domain through
    a synchroniser — the async-FIFO shape: gray-coded write pointer →
    multi-flop synchroniser in the read domain → empty flag → read
    pointer → read address. CDC-026 fires when the read port's address /
    enable cone (:func:`_memory_control_cone`) receives **no** crossing
    from the write clock at all: the reader cannot know which words are
    stable, so it can sample one mid-write.

    The rule proves a structural dependence, not the protocol. A control
    crossing that is itself broken (binary pointer, single flop) is
    reported by the ordinary crossing rules (CDC-004 / CDC-001), not
    here. Nothing structural shows that the read never addresses the
    word being written — that is the FIFO's full/empty arithmetic.

    Severity ``error``: with no control path inside the analysed design
    the hazard is as unambiguous as an unsynchronised flop crossing
    (CDC-001). A memory whose reads are separated from writes by a
    protocol outside the netlist (a quasi-static table written only
    during configuration, an external handshake) is waived by memory
    name.
    """
    if clock_spec is None:
        return []
    if ctx is None:
        ctx = _build_context(module, clock_spec)
    records = memory_crossings(module, crossings, clock_spec, ctx)
    records += boundary_memory_crossings(module, crossings, clock_spec, ctx)
    groups = cdc_026_groups(records)
    violations: list[Violation] = []
    for (memory, read_clock), records in groups.items():
        write_clocks = ", ".join(
            f"`{w}`" for w in sorted({m.write_clock for m in records})
        )
        violations.append(
            Violation(
                rule_id="CDC-026",
                severity="error",
                message=(
                    f"dual-clock memory `{memory}` is written on {write_clocks} "
                    f"and read on `{read_clock}` (asynchronous), but no "
                    f"crossing from the write clock "
                    f"reaches the read port's address/enable logic — nothing "
                    f"tells the reader which words are stable, so a read can "
                    f"sample a word while it is being written. Gate the read "
                    f"side on a pointer synchronised from the write domain "
                    f"(the async-FIFO shape: gray-coded pointer through a "
                    f">=2-flop synchroniser into `{read_clock}`), or waive "
                    f"CDC-026 for `{memory}` if reads are separated from "
                    f"writes by a protocol outside this netlist."
                ),
                cell_name=records[0].read_cell,
            )
        )
    return violations


RULES: dict[str, RuleFn] = {
    "CDC-001": check_cdc_001,
    "CDC-002": check_cdc_002,
    "CDC-003": check_cdc_003,
    "CDC-004": check_cdc_004,
    "CDC-005": check_cdc_005,
    "CDC-006": check_cdc_006,
    "RDC-001": check_rdc_001,
    "RDC-002": check_rdc_002,
    "RDC-003": check_rdc_003,
    "RDC-004": check_rdc_004,
    "RDC-005": check_rdc_005,
    "RDC-006": check_rdc_006,
    "RDC-007": check_rdc_007,
    "RDC-008": check_rdc_008,
    "CDC-008": check_cdc_008,
    "CDC-009": check_cdc_009,
    "CDC-010": check_cdc_010,
    "CDC-011": check_cdc_011,
    "CDC-012": check_cdc_012,
    "CDC-013": check_cdc_013,
    "CDC-014": check_cdc_014,
    "CDC-015": check_cdc_015,
    "CDC-016": check_cdc_016,
    "CDC-017": check_cdc_017,
    "CDC-018": check_cdc_018,
    "CDC-019": check_cdc_019,
    "CDC-020": check_cdc_020,
    "CDC-021": check_cdc_021,
    "CDC-022": check_cdc_022,
    "CDC-023": check_cdc_023,
    "CDC-024": check_cdc_024,
    "CDC-025": check_cdc_025,
    "CDC-026": check_cdc_026,
}


_OUTPUT_LABEL = re.compile(r"top-level output `([^`\[]+)")


def _stub_assumptions(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None,
    ctx: _RuleContext,
    found: list[Violation],
) -> list[StubAssumption]:
    """Where an undeclared bodyless stub's reading decided a verdict
    (rtl-buddy-cdc#411): :class:`StubAssumption` advisories.

    - CDC-012: a stub payload taken as held because an acknowledge from
      the destination enters the stub (:func:`_cdc_012_boundary`).
    - CDC-024 / CDC-025: the two rules replayed with every undeclared
      stub output reached combinationally from every data input pin of
      the stub; each finding the replay adds to ``found`` is one the
      stub's reading (no path through it) kept quiet.

    Free when the design has no undeclared stub output.
    """
    stub_sources = [s for s in ctx.boundary_sources.values() if s.stub is not None]
    if not stub_sources:
        return []
    out: list[StubAssumption] = []
    flops_by_name = {f.cell.name: f for f in ctx.flops}
    fanin_cache: dict[str, set[str]] = {}
    for c in crossings:
        if (
            c.src_flop is None
            and c.src_boundary is not None
            and c.width > 1
            and c.src_clock != UNCONSTRAINED_SENTINEL
        ):
            bsrc = _boundary_source_of(c, ctx)
            if bsrc is not None and bsrc.stub is not None:
                _cdc_012_boundary(
                    module, c, ctx, flops_by_name, fanin_cache, assumptions=out
                )
    if clock_spec is None or not any(s.assumed_feedthrough for s in stub_sources):
        return out
    # Only an output whose cone (as the rules just walked it) stops at an
    # undeclared stub output can change: skip the replay when none does.
    assumed_bits = {
        b for b, src in ctx.boundary_sources.items() if src.assumed_feedthrough
    }
    memo = ctx.output_launch_memo.get(id(clock_spec))
    if memo is not None and not any(
        assumed_bits & cone for _q, _p, cone in memo._cones.values()
    ):
        return out
    replay = replace(
        ctx,
        boundary_sources={
            b: (
                replace(src, feedthrough=src.feedthrough + src.assumed_feedthrough)
                if src.assumed_feedthrough
                else src
            )
            for b, src in ctx.boundary_sources.items()
        },
        output_launch_memo={},
    )
    have = {
        (v.rule_id, v.severity, m.group(1))
        for v in found
        if v.rule_id in ("CDC-024", "CDC-025")
        and (m := _OUTPUT_LABEL.search(v.message)) is not None
    }
    idx = _output_launch_index(module, clock_spec, replay)
    for v in check_cdc_024(module, crossings, clock_spec, ctx=replay) + check_cdc_025(
        module, crossings, clock_spec, ctx=replay
    ):
        m = _OUTPUT_LABEL.search(v.message)
        if m is None or (v.rule_id, v.severity, m.group(1)) in have:
            continue
        stubs = _assumed_stubs(idx.cone(m.group(1))[2], replay)
        if not stubs:
            continue
        first = stubs[0]
        inst, _, port = first.label.rpartition(".")
        out.append(
            StubAssumption(
                rule_id=v.rule_id,
                instance=inst,
                module=first.stub or "",
                port=port,
                message=(
                    f"read as having no combinational path through bodyless "
                    f"stub output(s) {', '.join(f'`{s.label}`' for s in stubs)}; "
                    f"if one exists, {v.rule_id} applies: {v.message}"
                ),
            )
        )
    return out


def _tag_handshake_related(violations: list[Violation]) -> list[Violation]:
    """Reporter refinement (G-5): link CDC-001 / CDC-002 findings to a
    paired CDC-012 finding on the same async domain pair.

    The two rule families catch *different views* of the same
    incomplete-handshake protocol — CDC-012 sees "gated bus with no
    synced-back ack", CDC-001 / CDC-002 sees "src→dst single-bit
    crossing lacks a 2FF sync chain" — and a user looking at one
    finding shouldn't have to mentally correlate the other.

    Detection is by *async domain pair*: for every CDC-012 finding,
    record its ``(src_clock, dst_clock)`` (the gated bus's src→dst
    direction); for every CDC-001 / CDC-002 finding whose
    ``crossing.src_clock`` / ``dst_clock`` matches that pair in either
    direction, append a one-line ``[handshake-related]`` tag naming
    the gated bus's source flop. The tag is a *pure suffix* on
    ``Violation.message`` — no field changes, no new violations.

    No-op when the violations list has no CDC-012 finding (the common
    case).
    """
    cdc_012_by_pair: dict[frozenset[str], Violation] = {}
    for v in violations:
        if v.rule_id != "CDC-012" or v.crossing is None:
            continue
        cdc_012_by_pair.setdefault(
            frozenset({v.crossing.src_clock, v.crossing.dst_clock}), v
        )
    if not cdc_012_by_pair:
        return violations

    out: list[Violation] = []
    for v in violations:
        if v.rule_id not in {"CDC-001", "CDC-002"} or v.crossing is None:
            out.append(v)
            continue
        pair_key = frozenset({v.crossing.src_clock, v.crossing.dst_clock})
        partner = cdc_012_by_pair.get(pair_key)
        if partner is None or partner.crossing is None:
            out.append(v)
            continue
        gated_src = partner.crossing.src_flop
        gated_dst = partner.crossing.dst_flop
        src_name = (
            gated_src.name if gated_src is not None else partner.crossing.src_name
        )
        dst_name = gated_dst.name
        tagged = Violation(
            rule_id=v.rule_id,
            severity=v.severity,
            message=(
                f"{v.message}\n"
                f"  [handshake-related] same async domain pair "
                f"({v.crossing.src_clock} ↔ {v.crossing.dst_clock}) carries "
                f"a CDC-012-firing gated bus crossing "
                f"({src_name} → {dst_name}). The complete fix is a req/ack "
                f"handshake — synchronise the ack back to "
                f"{partner.crossing.src_clock} and use it to retire the "
                f"gated bus."
            ),
            crossing=v.crossing,
            cell_name=v.cell_name,
        )
        out.append(tagged)
    return out


def _tag_async_via(violations: list[Violation]) -> list[Violation]:
    """Name the co-located clock a crossing is asynchronous through (#330).

    A flop behind a port carrying several clocks (``create_clock -add``)
    is in the port's primary clock, and every rule message names that
    primary. When the crossing is asynchronous only through another
    clock on the port, :func:`~rtl_buddy_cdc.domain.filter_async` stamps
    that pair on :attr:`Crossing.async_via`; this appends it to the
    message so the finding names the clock it is actually asynchronous
    to. A pure suffix, like the G-5 tag — no field changes, no new
    findings, and a no-op on every design without a multi-clock port.
    """
    out: list[Violation] = []
    for v in violations:
        c = v.crossing
        if c is None or c.async_via is None:
            out.append(v)
            continue
        src, dst = c.async_via
        swaps = [
            f"{added} shares the port of {primary}"
            for primary, added in ((c.src_clock, src), (c.dst_clock, dst))
            if added != primary
        ]
        out.append(
            replace(
                v,
                message=(
                    f"{v.message}\n"
                    f"  [multi-clock port] asynchronous as {src} → {dst} "
                    f"({'; '.join(swaps)}, declared with create_clock -add)"
                ),
            )
        )
    return out


def run_all(
    module: Module,
    crossings: list[Crossing],
    clock_spec: ClockSpec | None = None,
    required_depth: int = 2,
    *,
    reset_hints: ResetHints | None = None,
    cdc_010_heuristic: bool = True,
    cdc_018_depth_threshold: int = CDC_018_DEFAULT_THRESHOLD,
    boundary_modules: frozenset[str] = frozenset(),
    blackbox_modules: frozenset[str] = frozenset(),
    boundary_clock_pins: dict[str, frozenset[str]] | None = None,
    boundary_sync_depth: dict[str, int] | None = None,
    boundary_reconvergence: dict[str, frozenset[frozenset[str]]] | None = None,
    boundary_user_syncs: frozenset[str] = frozenset(),
    boundary_sink_clocks: dict[str, str | None] | None = None,
    boundary_chain_exits: dict[str, Bit] | None = None,
    boundary_chain_stages: dict[str, tuple[tuple[str, int], ...]] | None = None,
    boundary_sources: dict[Bit, BoundarySource] | None = None,
    boundary_sink_comb_hops: dict[str, int] | None = None,
    boundary_inter_stage: dict[str, str] | None = None,
    boundary_reset_pins: dict[str, tuple[ResetPinFact, ...]] | None = None,
    boundary_pin_facts: dict[str, PinFacts] | None = None,
    max_depth: int = 16,
    sync_primitives: frozenset[str] = frozenset(),
    ignore_scan_mode: bool = False,
    assumptions: list[StubAssumption] | None = None,
) -> list[Violation]:
    # DFT scan-mode suppression (#45), opt-in via ``--ignore-scan-mode``.
    # Filtering here — once, on the shared crossing list — rather than in
    # each rule is what keeps the promise checkable: EVERY rule that
    # consumes crossings honours it identically, and no rule can drift
    # into honouring it differently. Rules that walk the clock network
    # instead of the crossing list (CDC-010, CDC-023) are deliberately
    # untouched: a scan mux is a real clock-network structure, and
    # "don't flag the data crossings behind my scan mux" is not the same
    # claim as "the mux itself is fine".
    #
    # Default is OFF: without the flag the behaviour is unchanged, which
    # is the conservative side to fail on — a DFT structure that is
    # genuinely live in mission mode is a real hazard.
    if ignore_scan_mode:
        crossings = [c for c in crossings if not c.scan_mode]
    # Build the cached structural views once and thread them through
    # every rule. See :class:`_RuleContext` for the motivation —
    # before this change, ``assign_domains`` / ``find_flops`` /
    # ``_bit_drivers`` were each rebuilt per rule, with
    # ``_sync_chain_depth`` re-scanning every flop per chain-extension
    # step (the worst hot path).
    ctx = _build_context(
        module,
        clock_spec,
        reset_hints=reset_hints,
        boundary_modules=boundary_modules,
        blackbox_modules=blackbox_modules,
        boundary_clock_pins=boundary_clock_pins,
        boundary_sync_depth=boundary_sync_depth,
        boundary_reconvergence=boundary_reconvergence,
        boundary_user_syncs=boundary_user_syncs,
        boundary_sink_clocks=boundary_sink_clocks,
        boundary_chain_exits=boundary_chain_exits,
        boundary_chain_stages=boundary_chain_stages,
        boundary_sources=boundary_sources,
        boundary_sink_comb_hops=boundary_sink_comb_hops,
        boundary_inter_stage=boundary_inter_stage,
        boundary_reset_pins=boundary_reset_pins,
        boundary_pin_facts=boundary_pin_facts,
        max_depth=max_depth,
    )
    out: list[Violation] = []
    for rule_id, rule in RULES.items():
        if rule_id == "CDC-002":
            out.extend(
                check_cdc_002(module, crossings, clock_spec, required_depth, ctx=ctx)
            )
        elif rule_id == "CDC-010":
            out.extend(
                check_cdc_010(
                    module,
                    crossings,
                    clock_spec,
                    ctx=ctx,
                    use_heuristic=cdc_010_heuristic,
                )
            )
        elif rule_id == "CDC-022":
            out.extend(
                check_cdc_022(
                    module,
                    crossings,
                    clock_spec,
                    required_depth,
                    ctx=ctx,
                    sync_primitives=sync_primitives,
                )
            )
        elif rule_id == "CDC-018":
            out.extend(
                check_cdc_018(
                    module,
                    crossings,
                    clock_spec,
                    cdc_018_depth_threshold,
                    ctx=ctx,
                )
            )
        else:
            out.extend(rule(module, crossings, clock_spec, ctx=ctx))
    # rtl-buddy-cdc#411: where reading an undeclared bodyless stub decided
    # a verdict, the caller collects it as an advisory.
    if assumptions is not None:
        assumptions.extend(_stub_assumptions(module, crossings, clock_spec, ctx, out))
    # Reporter refinement (G-5, rtl-buddy-cdc#214): annotate CDC-001 /
    # CDC-002 findings that share an async domain pair with a CDC-012
    # finding so the user sees the missing-ack relationship without
    # having to correlate the two findings manually.
    return _tag_async_via(_tag_handshake_related(out))


# --- per-crossing synchroniser verdict (domain map, #307) -------------------

# Every value :func:`crossing_synchronizer` and
# :func:`clock_network_synchronizer` can return. Published in the
# domain map's ``crossings[].synchronizer`` /
# ``clock_network_crossings[].synchronizer`` (schema 1.2), so the set is
# part of the public JSON contract: add values freely, never rename one.
# ``"fifo"`` is returned only by :func:`memory_synchronizer`, for the
# domain map's ``memory_crossings[]`` (#326).
SYNCHRONIZER_SCHEMES: tuple[str, ...] = (
    "2ff",
    "pulse",
    "gray",
    "handshake",
    "mux",
    "static",
    "glitchless",
    "fifo",
)


def crossing_synchronizer(
    module: Module,
    c: Crossing,
    ctx: _RuleContext,
) -> str | None:
    """The synchroniser scheme the rule pack recognises at ``c``'s
    destination, or ``None`` when it recognises none.

    This adds no recognition of its own: each branch is a predicate a
    rule already uses to decide the crossing is protected, consulted in
    the order that rule consults it, so the verdict cannot drift from
    what lint actually accepts. Being recognised is not being clean —
    a ``"2ff"`` crossing can still carry CDC-003 (comb before the
    chain) — which is why the domain map publishes the findings next
    to the scheme.

    Single-bit crossings (CDC-001's exemptions):

    - ``"2ff"`` — the destination is tagged ``(* cdc_sync *)`` (or an
      alias), or :func:`_effective_sync_chain_depth` finds a chain of
      >= 2 dst-domain flops (boundary sinks use the depth the
      compositional pass proved). ``"2ff"`` names the multi-flop
      synchroniser family, not the exact depth: a 3-flop chain is
      ``"2ff"`` too.
    - ``"pulse"`` — that chain *and* the toggle source /
      XOR-tail shape CDC-013 accepts as the pulse synchroniser
      (:func:`pulse.classify_toggle_d_pin` +
      :func:`_has_xor_tail_pulse_recovery`).
    - ``"handshake"`` — the destination is tagged ``(* cdc_handshake *)``,
      or it captures under an enable synchronised from the source domain
      from a source held by a synced-back acknowledge
      (:func:`_single_bit_handshake_capture`, rtl-buddy-cdc#368).
    - ``"static"`` — the source is tagged ``(* cdc_static *)``.

    Multi-bit crossings (CDC-004's exemptions, then CDC-012's):

    - ``"gray"`` — the source is tagged ``(* cdc_gray *)``, or it is
      structurally gray-encoded (:func:`_is_gray_encoded_source`) and
      the destination is either a lane-aligned multi-bit sync chain
      (CDC-004) or a gated load (CDC-012's gray exemption).
    - ``"static"`` — the source is tagged ``(* cdc_static *)``.
    - ``"handshake"`` — the destination only loads under a dst-domain
      enable (:func:`_is_gated_bus_crossing`) and the source holds the
      payload behind a synced-back ack
      (:func:`_has_dst_to_src_feedback`) or either endpoint is tagged
      ``(* cdc_handshake *)`` — the shape CDC-012 stays silent on.
    - ``"mux"`` — the gated-load shape without that ack feedback
      (a mux / load-enable synchroniser). CDC-012 decides whether the
      missing hold is a finding; ``"mux"`` only says the destination
      capture is gated.
    """
    src = c.src_flop
    dst_name = c.dst_flop.cell.name
    if c.width == 1:
        if dst_name in ctx.user_syncs:
            return "2ff"
        if dst_name in ctx.user_handshakes:
            return "handshake"
        if src is not None and src.cell.name in ctx.user_statics:
            return "static"
        depth = _effective_sync_chain_depth(module, c.dst_flop, c.dst_clock, ctx)
        if depth < 2:
            if (
                _inter_stage_comb_name(c.dst_flop, ctx) is None
                and _single_bit_handshake_capture(module, c, ctx) == "handshake"
            ):
                return "handshake"
            return None
        if src is not None and _is_pulse_synchronizer_source(module, src, ctx):
            if _has_xor_tail_pulse_recovery(c.dst_flop, c.dst_clock, ctx, module):
                return "pulse"
        return "2ff"
    if src is not None and src.cell.name in ctx.user_grays:
        return "gray"
    if src is not None and src.cell.name in ctx.user_statics:
        return "static"
    if (
        src is not None
        and _is_multibit_sync_first_stage(
            module, c.dst_flop, c.dst_clock, ctx.domains, ctx.flops_by_d, ctx=ctx
        )
        and _is_gray_encoded_source(module, src, ctx.bit_drivers)
    ):
        return "gray"
    if not (
        _is_gated_bus_crossing(
            module, c, ctx.domains, ctx.bit_drivers, ctx.reader_counts
        )
        or _gated_into_boundary(c, ctx)
    ):
        return None
    if src is not None and _is_gray_encoded_source(module, src, ctx.bit_drivers):
        return "gray"
    if src is not None and (
        src.cell.name in ctx.user_handshakes
        or dst_name in ctx.user_handshakes
        or _has_dst_to_src_feedback(
            module,
            c,
            ctx.domains,
            ctx.bit_drivers,
            {f.cell.name: f for f in ctx.flops},
            excluded=_ack_walk_excluded(ctx),
            boundary_sources=ctx.boundary_sources or None,
        )
    ):
        return "handshake"
    return "mux"


def _is_pulse_synchronizer_source(module: Module, src: Flop, ctx: _RuleContext) -> bool:
    """CDC-013's toggle-source test (``D = en ? ~Q : Q``), standalone."""
    d_bits = src.cell.connections.get("D", ())
    q_bits = src.cell.connections.get("Q", ())
    if len(d_bits) != 1 or len(q_bits) != 1:
        return False
    return (
        classify_toggle_d_pin(
            d_bits[0], q_bits[0], module, ctx.bit_drivers, flop=src.cell
        )
        == "toggle"
    )


def clock_network_synchronizer(
    module: Module,
    control_cell: str,
    control_pin: str,
    ctx: _RuleContext,
) -> str | None:
    """The scheme the rule pack recognises on a clock-network crossing.

    CDC-010's only exemption for a foreign-domain control pin is the
    ``(* glitchless_clock_mux *)`` promise on the select net, which
    yields ``"glitchless"``. Anything else is ``None``: a clock-network
    crossing is by construction a control flop async to every clock the
    cell gates, and no synchroniser at a sink can recover a chopped
    clock.
    """
    cell = module.cells.get(control_cell)
    if cell is None or not ctx.user_glitchless_mux_bits:
        return None
    bits = cell.connections.get(control_pin, ())
    if any(isinstance(b, int) and b in ctx.user_glitchless_mux_bits for b in bits):
        return "glitchless"
    return None


def memory_synchronizer(
    module: Module,
    mc: MemoryCrossing,
    ctx: _RuleContext,
) -> str | None:
    """The scheme the rule pack recognises on a memory crossing (#326).

    ``"fifo"`` when at least one of its control crossings (the write-
    domain information gating the read port) is itself recognised by
    :func:`crossing_synchronizer` — the async-FIFO shape. ``None``
    otherwise: either no control crossing at all (CDC-026 fires) or
    only unrecognised ones (the ordinary crossing rules fire on those).
    """
    for c in mc.control:
        if crossing_synchronizer(module, c, ctx) is not None:
            return "fifo"
    return None
