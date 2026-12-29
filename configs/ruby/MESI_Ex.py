# Copyright (c) 2006-2007 The Regents of The University of Michigan
# Copyright (c) 2009,2015 Advanced Micro Devices, Inc.
# Copyright (c) 2013 Mark D. Hill and David A. Wood
# Copyright (c) 2020 ARM Limited
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met: redistributions of source code must retain the above copyright
# notice, this list of conditions and the following disclaimer;
# redistributions in binary form must reproduce the above copyright
# notice, this list of conditions and the following disclaimer in the
# documentation and/or other materials provided with the distribution;
# neither the name of the copyright holders nor the names of its
# contributors may be used to endorse or promote products derived from
# this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
# A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
# OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
# LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
# THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

"""Exclusive LLC for local memory, CXL.mem or a mix of the two."""

from m5.objects import (
    LRURP,
    Directory_Controller,
    DMA_Controller,
    DMASequencer,
    L0Cache_Controller,
    L1Cache_Controller,
    L2Cache_Controller,
    MessageBuffer,
    RubyCache,
    RubyDirectoryMemory,
    RubyPrefetcher,
    RubySequencer,
    SnoopFilter_Controller,
)

from .Ruby import create_topology, send_evicts


def define_options(parser):
    parser.add_argument(
        "--lru-owner-migration",
        action="store_true",
        help="Allow one dirty handoff, with a local LRU veto at the candidate",
    )
    parser.add_argument(
        "--lru-latency",
        type=int,
        help="Candidate lookup and decision cycles (default 2)",
    )
    parser.add_argument(
        "--lru-ignore-veto",
        action="store_true",
        help="Experiment only: keep one handoff and reply timing, accept any resident",
    )
    parser.add_argument(
        "--selective-owner-migration",
        action="store_true",
        help="In Owned, migrate at most once per dirty sharing phase and only with 1-2 readers",
    )
    parser.add_argument(
        "--owner-decision-latency",
        type=int,
        help="Additional Home cycles per selective admission, including writebacks (default 2)",
    )
    parser.add_argument(
        "--owner-migration",
        action="store_true",
        help="Negotiate dirty responsibility with a remaining reader on Owned eviction",
    )
    parser.add_argument(
        "--owned",
        action="store_true",
        help="Allow one private cache to own a dirty shared line (dual DRAM)",
    )
    parser.add_argument(
        "--l1-xor-index",
        action="store_true",
        help="Fold the next physical address field into the private L1 set index",
    )
    parser.add_argument(
        "--l1-index-extra-cycle",
        action="store_true",
        help="Sensitivity control, add one cycle to the L0 to L1 path with XOR",
    )
    for option, help_text in (
        ("read-downgrade", "Keep the owner's shared L0 copy on O + GetS"),
        ("local-c2c", "Prefer a sharer on the requester's socket on S + GetS"),
    ):
        group = parser.add_mutually_exclusive_group()
        group.add_argument(
            "--" + option,
            action="store_true",
            default=None,
            help=help_text + " (default on dual socket)",
        )
        group.add_argument(
            "--no-" + option,
            action="store_false",
            dest=option.replace("-", "_"),
            help="Disable " + option,
        )
    forwarding = parser.add_mutually_exclusive_group()
    forwarding.add_argument(
        "--shared-c2c",
        action="store_true",
        help="Serve S + GetS from a private sharer (default on dual socket)",
    )
    forwarding.add_argument(
        "--no-shared-c2c",
        dest="shared_c2c",
        action="store_false",
        help="Refetch S + GetS from memory, keeping owner transfers enabled",
    )
    parser.set_defaults(shared_c2c=None)
    parser.add_argument(
        "--memory-mode",
        choices=("local", "cxl", "mixed"),
        default="local",
        help="Local DRAM, CXL.mem, or both (mixed requires the CPU entry point)",
    )
    parser.add_argument(
        "--cxl-latency",
        type=int,
        default=20,
        help="One-way link latency in Ruby cycles",
    )
    parser.add_argument(
        "--cxl-rate",
        type=int,
        default=1,
        help="Messages delivered per cycle in each direction",
    )
    parser.add_argument("--l0i_size", default="4KiB")
    parser.add_argument("--l0d_size", default="4KiB")
    parser.add_argument("--l0i_assoc", type=int, default=2)
    parser.add_argument("--l0d_assoc", type=int, default=2)


def create_system(options, full_system, system, dma_ports, bootmem, ruby_system, cpus):
    sockets = getattr(options, "num_sockets", 1)
    dual = sockets == 2
    if options.l1_xor_index and not dual:
        raise ValueError("--l1-xor-index requires dual-socket DRAM")
    if options.l1_index_extra_cycle and not options.l1_xor_index:
        raise ValueError("--l1-index-extra-cycle requires --l1-xor-index")
    if (options.read_downgrade or options.local_c2c) and not dual:
        raise ValueError("--read-downgrade and --local-c2c require dual-socket DRAM")
    downgrade = dual if options.read_downgrade is None else options.read_downgrade
    if options.owned and (not dual or not downgrade or options.memory_mode != "local"):
        raise ValueError("--owned requires dual-socket DRAM with read downgrade")
    lru = options.lru_owner_migration
    if options.lru_ignore_veto and not lru:
        raise ValueError("--lru-ignore-veto requires --lru-owner-migration")
    if lru and options.selective_owner_migration:
        raise ValueError("Choose only one selective migration policy")
    if options.lru_latency is not None and (not lru or options.lru_latency < 1):
        raise ValueError(
            "--lru-latency requires --lru-owner-migration and positive cycles"
        )
    selective = options.selective_owner_migration or lru
    migrate = options.owner_migration or selective
    if migrate and not options.owned:
        raise ValueError("--owner-migration requires --owned")
    delay = options.owner_decision_latency
    if delay is not None and (not selective or delay < 1):
        raise ValueError(
            "--owner-decision-latency requires --selective-owner-migration and a positive cycle count"
        )
    shared = dual if options.shared_c2c is None else options.shared_c2c
    local = dual if options.local_c2c is None else options.local_c2c
    mixed = options.memory_mode == "mixed"
    use_cxl = options.memory_mode in ("cxl", "mixed")
    if full_system or bootmem is not None:
        raise ValueError("MESI_Ex requires timing memory without boot ROM")
    if (
        sockets not in (1, 2)
        or (dual and (use_cxl or options.num_cpus != 8))
        or options.num_dirs != sockets
        or options.num_l2caches != sockets
        or len(system.mem_ranges) != (2 if mixed or dual else 1)
        or options.cacheline_size != 64
    ):
        raise ValueError(
            "Expected one home per socket, 64-byte lines and 2x4 cores for ccNUMA"
        )
    ranges = system.mem_ranges
    if int(ranges[0].start) or (
        (mixed or dual) and int(ranges[1].start) != ranges[0].size()
    ):
        raise ValueError("Expected contiguous physical ranges starting at zero")
    cxl_base = int(ranges[-1].start) if use_cxl else 0
    cxl_end = cxl_base + ranges[-1].size() if use_cxl else 0
    if not use_cxl and dma_ports:
        raise ValueError("Device DMA ports require CXL or mixed memory")
    if use_cxl and (options.cxl_latency < 1 or options.cxl_rate < 1):
        raise ValueError("CXL latency and rate must be positive")
    if options.access_backing_store:
        raise ValueError("MESI_Ex requires a single backing memory")

    ruby = ruby_system
    network = ruby.network
    network.number_of_virtual_networks = 3

    def outgoing():
        buffer = MessageBuffer()
        buffer.out_port = network.in_port
        return buffer

    def incoming():
        buffer = MessageBuffer()
        buffer.in_port = network.out_port
        return buffer

    def cache(size, assoc, instruction=False):
        return RubyCache(
            size=size,
            assoc=assoc,
            start_index_bit=6,
            is_icache=instruction,
            replacement_policy=LRURP(),
        )

    def link():
        if not use_cxl:
            return MessageBuffer()
        # Random delay injection would replace the configured flight time.
        return MessageBuffer(
            ordered=True, randomization="disabled", max_dequeue_rate=options.cxl_rate
        )

    l0s, l1s, sequencers = [], [], []
    for i in range(options.num_cpus):
        dcache = cache(options.l0d_size, options.l0d_assoc)
        seq = RubySequencer(
            version=i, dcache=dcache, ruby_system=ruby, clk_domain=cpus[i].clk_domain
        )
        l0 = L0Cache_Controller(
            version=i,
            ruby_system=ruby,
            sequencer=seq,
            Dcache=dcache,
            Icache=cache(options.l0i_size, options.l0i_assoc, True),
            clk_domain=cpus[i].clk_domain,
            # Invalidate the LR reservation even when SM -> IM keeps the
            # tag. O3 also needs snoops for its load/store queue. The v23.1
            # send_evicts() O3 instance check misses string CPU names.
            send_evictions=send_evicts(options)
            or options.cpu_type in ("RiscvTimingSimpleCPU", "RiscvO3CPU"),
            enable_prefetch=False,
            prefetcher=RubyPrefetcher(
                num_streams=16,
                unit_filter=256,
                nonunit_filter=256,
                train_misses=5,
                num_startup_pfs=4,
                cross_page=True,
            ),
            mandatoryQueue=MessageBuffer(),
            prefetchQueue=MessageBuffer(),
            bufferToL1=MessageBuffer(ordered=True),
            bufferFromL1=MessageBuffer(ordered=True),
        )
        l1 = L1Cache_Controller(
            version=i,
            ruby_system=ruby,
            cache=cache(options.l1d_size, options.l1d_assoc),
            bufferFromL0=l0.bufferToL1,
            bufferToL0=l0.bufferFromL1,
            requestToL2=outgoing(),
            responseToL2=outgoing(),
            unblockToL2=outgoing(),
            requestFromL2=incoming(),
            responseFromL2=incoming(),
        )
        if downgrade:
            l1.read_downgrade = True
        if options.owned:
            l1.owned = True
            l1.owner_migration = migrate
            if lru:
                l1.lru_owner_migration = not options.lru_ignore_veto
                l1.lru_latency = options.lru_latency or 2
        if options.l1_xor_index:
            # This is the physically addressed private level below L0.
            # Neither the split L0 nor the address-homed victim LLC moves.
            l1.cache.xor_index = True
            if options.l1_index_extra_cycle:
                # Keep both message classes ordered on the shared FIFO.
                l0.request_latency = 3
                l0.response_latency = 3
        setattr(ruby, f"l0_cntrl{i}", l0)
        setattr(ruby, f"l1_cntrl{i}", l1)
        l0s.append(l0)
        l1s.append(l1)
        sequencers.append(seq)

    # Each PA is owned by one combined Home/LLC. The full map retains
    # global L1 identities so probes and direct data take the actual link.
    backends, groups = [], []
    for index in range(sockets):
        owned = [ranges[index]] if dual else ranges
        home = L2Cache_Controller(
            version=index,
            ruby_system=ruby,
            addr_ranges=owned,
            L2cache=cache(options.l2_size, options.l2_assoc),
            directory=RubyDirectoryMemory(addr_ranges=owned),
            requests=incoming(),
            responses=incoming(),
            unblocks=incoming(),
            probes=outgoing(),
            grants=outgoing(),
            use_cxl=use_cxl,
            cxl_base=cxl_base,
            cxl_end=cxl_end,
            shared_c2c=shared,
            backend_latency=options.cxl_latency if use_cxl else 1,
            toBackend=link(),
            fromBackend=link(),
            toLocal=MessageBuffer(),
            fromLocal=MessageBuffer(),
        )
        if shared and local:
            home.local_c2c = True
        if options.owned:
            home.owned = True
            home.owner_migration = migrate
            if selective:
                home.selective_owner_migration = True
                home.lru_owner_migration = lru
                home.owner_decision_latency = 2 if delay is None else delay
        backend = Directory_Controller(
            version=index,
            ruby_system=ruby,
            cxl_base=cxl_base,
            cxl_end=cxl_end,
            fromLocal=home.toLocal,
            toLocal=home.fromLocal,
            requestToDir=incoming(),
            requestToMemory=MessageBuffer(),
            responseFromMemory=MessageBuffer(),
            deviceRequests=MessageBuffer(),
            fromClient=MessageBuffer() if use_cxl else home.toBackend,
            cxlHostWrites=home.toBackend if use_cxl else MessageBuffer(),
            toClient=MessageBuffer() if use_cxl else home.fromBackend,
        )
        suffix = str(index) if dual else ""
        setattr(ruby, "home" + suffix, home)
        setattr(ruby, "backend" + suffix, backend)
        backends.append(backend)
        if dual:
            cores = slice(4 * index, 4 * (index + 1))
            groups.append(l0s[cores] + l1s[cores] + [home, backend])
    if dual:
        from .MESI_Ex_NUMA import DualSocket

        return sequencers, backends, DualSocket(groups)
    nodes = l0s + l1s + [ruby.home, ruby.backend]
    if not use_cxl:
        return sequencers, [ruby.backend], create_topology(nodes, options)

    ruby.sf = SnoopFilter_Controller(
        version=0,
        ruby_system=ruby,
        cxl_latency=options.cxl_latency,
        directory=RubyDirectoryMemory(addr_ranges=[ranges[-1]]),
        fromHost=ruby.home.toBackend,
        toHost=ruby.home.fromBackend,
        deviceRequests=ruby.backend.deviceRequests,
        deviceResponses=outgoing(),
        toBackend=ruby.backend.fromClient,
        fromBackend=ruby.backend.toClient,
    )
    devices = []
    for i, port in enumerate(dma_ports):
        seq = DMASequencer(version=i, ruby_system=ruby)
        ctrl = DMA_Controller(
            version=i,
            ruby_system=ruby,
            dma_sequencer=seq,
            mandatoryQueue=MessageBuffer(),
            requestToDir=outgoing(),
            responseFromDir=incoming(),
        )
        setattr(ruby, f"dma_cntrl{i}", ctrl)
        seq.in_ports = port
        devices.append(ctrl)

    nodes += devices + [ruby.sf]
    return sequencers, [ruby.backend], create_topology(nodes, options)
