#!/usr/bin/env python3
"""
Fat-tree topology (k-ary).

Run: sudo python3 topo/fat_tree.py --k 4

(Start Ryu controller first.)
"""

import argparse

from mininet.net import Mininet
from mininet.topo import Topo
from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.node import OVSSwitch, RemoteController


class OF13Switch(OVSSwitch):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("protocols", "OpenFlow13")
        super().__init__(*args, **kwargs)


class LocalRyuController(RemoteController):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("ip", "127.0.0.1")
        kwargs.setdefault("port", 6653)
        super().__init__(*args, **kwargs)


class FatTreeTopo(Topo):
    def __init__(self, k=4):
        self.k = k
        super().__init__()

    def build(self):
        k = self.k
        if k % 2 != 0 or k < 2:
            raise ValueError("k must be an even integer >= 2")

        pods = k
        edge_per_pod = k // 2
        agg_per_pod = k // 2
        core_rows = k // 2
        core_cols = k // 2
        num_core = (k // 2) ** 2
        num_agg = pods * agg_per_pod

        def core_dpid(row, col):
            idx = row * core_cols + col
            return 1 + idx

        def agg_dpid(pod, idx):
            return 1 + num_core + pod * agg_per_pod + idx

        def edge_dpid(pod, idx):
            return 1 + num_core + num_agg + pod * edge_per_pod + idx

        def fmt_dpid(dpid):
            return f"{dpid:016x}"

        core = {}
        for row in range(core_rows):
            for col in range(core_cols):
                name = f"c{row}_{col}"
                core[(row, col)] = self.addSwitch(name, dpid=fmt_dpid(core_dpid(row, col)))

        agg = {}
        edge = {}
        for pod in range(pods):
            for a in range(agg_per_pod):
                name = f"a{pod}_{a}"
                agg[(pod, a)] = self.addSwitch(name, dpid=fmt_dpid(agg_dpid(pod, a)))
            for e in range(edge_per_pod):
                name = f"e{pod}_{e}"
                edge[(pod, e)] = self.addSwitch(name, dpid=fmt_dpid(edge_dpid(pod, e)))
                for h in range(k // 2):
                    host_name = f"h{pod}_{e}_{h}"
                    host_ip = f"10.{pod}.{e}.{h + 2}/8"
                    host_mac = f"00:00:00:{pod:02x}:{e:02x}:{h + 2:02x}"
                    host = self.addHost(host_name, ip=host_ip, mac=host_mac)
                    self.addLink(edge[(pod, e)], host, port1=h + 1)

        for pod in range(pods):
            for e in range(edge_per_pod):
                for a in range(agg_per_pod):
                    edge_port = edge_per_pod + a + 1
                    agg_port = e + 1
                    self.addLink(edge[(pod, e)], agg[(pod, a)], port1=edge_port, port2=agg_port)

        for pod in range(pods):
            for a in range(agg_per_pod):
                for c in range(core_cols):
                    agg_port = agg_per_pod + c + 1
                    core_port = pod + 1
                    self.addLink(agg[(pod, a)], core[(a, c)], port1=agg_port, port2=core_port)


def parse_args():
    parser = argparse.ArgumentParser(description="Fat-tree topology")
    parser.add_argument("--k", type=int, default=4, help="k-ary fat-tree (even)")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    setLogLevel("info")
    topo = FatTreeTopo(k=args.k)
    net = Mininet(
        topo=topo,
        switch=OF13Switch,
        controller=LocalRyuController,
        autoSetMacs=False,
        autoStaticArp=True,
    )
    net.start()
    CLI(net)
    net.stop()
