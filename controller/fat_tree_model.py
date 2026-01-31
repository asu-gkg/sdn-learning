from collections import defaultdict


def infer_k(switch_count):
    if switch_count <= 0:
        return None
    k = int(round((4 * switch_count / 5) ** 0.5))
    if k % 2 == 0 and (5 * k * k) // 4 == switch_count:
        return k
    return None


def expected_links(k):
    return (k * k * k) // 2


def build_links(k):
    pods = k
    edge_per_pod = k // 2
    agg_per_pod = k // 2
    core_cols = k // 2
    num_core = (k // 2) ** 2
    num_agg = pods * agg_per_pod

    def core_dpid(row, col):
        return 1 + row * core_cols + col

    def agg_dpid(pod, idx):
        return 1 + num_core + pod * agg_per_pod + idx

    def edge_dpid(pod, idx):
        return 1 + num_core + num_agg + pod * edge_per_pod + idx

    adj = defaultdict(set)
    link_ports = {}
    inter_ports = defaultdict(set)

    def add_link(src, dst, src_port, dst_port):
        adj[src].add(dst)
        adj[dst].add(src)
        link_ports[(src, dst)] = src_port
        link_ports[(dst, src)] = dst_port
        inter_ports[src].add(src_port)
        inter_ports[dst].add(dst_port)

    for pod in range(pods):
        for e in range(edge_per_pod):
            for a in range(agg_per_pod):
                edge = edge_dpid(pod, e)
                agg = agg_dpid(pod, a)
                edge_port = edge_per_pod + a + 1
                agg_port = e + 1
                add_link(edge, agg, edge_port, agg_port)

    for pod in range(pods):
        for a in range(agg_per_pod):
            for c in range(core_cols):
                agg = agg_dpid(pod, a)
                core = core_dpid(a, c)
                agg_port = agg_per_pod + c + 1
                core_port = pod + 1
                add_link(agg, core, agg_port, core_port)

    return adj, link_ports, inter_ports


def edge_host_ports(k):
    num_core = (k // 2) ** 2
    num_agg = k * (k // 2)
    edge_start = 1 + num_core + num_agg
    edge_count = k * (k // 2)
    ports = set(range(1, k // 2 + 1))
    return {dpid: set(ports) for dpid in range(edge_start, edge_start + edge_count)}


def seed_hosts(k):
    pods = k
    edge_per_pod = k // 2
    num_core = (k // 2) ** 2
    num_agg = pods * (k // 2)

    def edge_dpid(pod, idx):
        return 1 + num_core + num_agg + pod * edge_per_pod + idx

    hosts = {}
    for pod in range(pods):
        for edge in range(edge_per_pod):
            dpid = edge_dpid(pod, edge)
            for host in range(k // 2):
                ip = f"10.{pod}.{edge}.{host + 2}"
                mac = f"00:00:00:{pod:02x}:{edge:02x}:{host + 2:02x}"
                hosts[ip] = {"dpid": dpid, "port": host + 1, "mac": mac}
    return hosts
