"""Two socket-local Ruby crossbars and their contiguous DRAM ranges."""

from common import FileSystemConfig, ObjectList
from m5.objects import DRAMInterface, MemCtrl, SimpleMemory
from topologies.BaseTopology import BaseTopology


class DualSocket(BaseTopology):
    description = "DualSocket"

    def __init__(self, sockets):
        if len(sockets) != 2 or any(len(nodes) != 10 for nodes in sockets):
            raise ValueError("Each socket needs four L0/L1 pairs, a home and a backend")
        self.sockets = sockets

    @classmethod
    def from_native(cls, ruby, directories, options):
        """Keep stock MESI's cluster-local LLCs and all controller queues."""
        if (
            options.num_cpus != 8
            or options.num_clusters != 2
            or options.num_l2caches != 2
            or len(directories) != 2
            or options.cacheline_size != 64
        ):
            raise ValueError("Expected two four-core clusters and one LLC per cluster")
        sockets = []
        for node, directory in enumerate(directories):
            cores = range(4 * node, 4 * node + 4)
            l0 = [getattr(ruby, f"l0_cntrl{i}") for i in cores]
            l1 = [getattr(ruby, f"l1_cntrl{i}") for i in cores]
            llc = getattr(ruby, f"l2_cntrl{node}")
            if int(llc.cluster_id) != node or any(
                int(c.cluster_id) != node or int(c.l2_select_num_bits) for c in l1
            ):
                raise ValueError("Native L1 must select its socket's single LLC")
            sockets.append(l0 + l1 + [llc, directory])
        return cls(sockets)

    def makeTopology(self, options, network, IntLink, ExtLink, Router):
        if options.network != "simple" or options.simple_physical_channels:
            raise ValueError(
                "DualSocket needs SimpleNetwork with shared vnet bandwidth"
            )
        if min(options.link_latency, options.socket_link_latency) < 1:
            raise ValueError("DualSocket link latencies must be positive")

        # Keep the same endpoint routers and pipelined local links as Crossbar.
        # The two hubs have the lowest router IDs. Topology.cc assigns output
        # ports in destination ID order, making throttle00 on each hub the
        # inter-socket output. All vnets share the configured per-direction width.
        hubs = [Router(router_id=i) for i in range(2)]
        routers = list(hubs)
        links, endpoints = [], []
        count = sum(map(len, self.sockets))

        def connect(src, dst, latency):
            links.append(
                IntLink(
                    link_id=count + len(links),
                    src_node=src,
                    dst_node=dst,
                    latency=latency,
                    bandwidth_factor=getattr(options, "socket_width", 16),
                )
            )

        for hub, nodes in zip(hubs, self.sockets):
            for controller in nodes:
                endpoint = Router(router_id=len(routers))
                routers.append(endpoint)
                endpoints.append(
                    ExtLink(
                        link_id=len(endpoints),
                        ext_node=controller,
                        int_node=endpoint,
                        latency=options.link_latency,
                        bandwidth_factor=getattr(options, "socket_width", 16),
                    )
                )
                connect(endpoint, hub, options.link_latency)
                connect(hub, endpoint, options.link_latency)
        connect(hubs[0], hubs[1], options.socket_link_latency)
        connect(hubs[1], hubs[0], options.socket_link_latency)
        network.topology = self.description
        network.routers = routers
        network.ext_links = endpoints
        network.int_links = links

    def registerTopology(self, options):
        for socket in range(2):
            cores = range(4 * socket, 4 * socket + 4)
            FileSystemConfig.register_node(cores, options.mem_size, socket)
            for core in cores:
                FileSystemConfig.register_cpu(socket, cores, core, [core])

    def setup_memory_controllers(self, system, ruby, directories, options):
        # The stock Ruby mapper stripes every range across every directory.
        # Give each home exactly one exclusive port to its own memory instead.
        ranges = system.mem_ranges
        if (
            len(directories) != 2
            or len(ranges) != 2
            or ranges[0].size() != ranges[1].size()
            or any(
                r.intlvBits or int(r.start) != i * r.size()
                for i, r in enumerate(ranges)
            )
            or options.mem_channels != 1
            or options.numa_high_bit
            or options.interleaving_bits
            or options.access_backing_store
        ):
            raise ValueError(
                "DualSocket needs two equal contiguous ranges, one channel each"
            )
        ruby.block_size_bytes = options.cacheline_size
        ruby.memory_size_bits = 48
        interface = ObjectList.mem_list.get(options.mem_type)
        controllers = []
        for socket, directory in enumerate(directories):
            if int(directory.version) != socket:
                raise ValueError("Directory order must match socket IDs")
            region = ranges[socket]
            directory.addr_ranges = [region]
            if hasattr(directory, "directory"):
                # Native MESI stores global metadata at Directory. MESI_Ex
                # stores it in the corresponding LLC/Home instead.
                directory.directory.addr_ranges = [region]
            if issubclass(interface, DRAMInterface):
                dram = interface(
                    range=region, enable_dram_powerdown=options.enable_dram_powerdown
                )
                controller = MemCtrl(dram=dram)
            elif issubclass(interface, SimpleMemory):
                controller = interface(range=region)
            else:
                raise TypeError("DualSocket needs DRAM or SimpleMemory")
            controller.port = directory.memory_out_port
            controllers.append(controller)
        system.mem_ctrls = controllers
