#!/usr/bin/env python3
"""
Linear topology: s1 -- s2 -- s3, each switch with one host.

Run: sudo python3 topo/linear.py

(Start Ryu controller first.)
"""

from mininet.net import Mininet
from mininet.topo import Topo
from mininet.cli import CLI
from mininet.log import setLogLevel
from mininet.node import OVSSwitch, RemoteController


class LinearTopo(Topo):
    """
    s1 ---- s2 ---- s3
    |       |       |
    h1      h2      h3
    """

    def build(self):
        s1, s2, s3 = self.addSwitch("s1"), self.addSwitch("s2"), self.addSwitch("s3")
        h1, h2, h3 = self.addHost("h1"), self.addHost("h2"), self.addHost("h3")
        self.addLink(s1, s2)
        self.addLink(s2, s3)
        self.addLink(s1, h1)
        self.addLink(s2, h2)
        self.addLink(s3, h3)


class OF13Switch(OVSSwitch):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("protocols", "OpenFlow13")
        super().__init__(*args, **kwargs)

if __name__ == "__main__":
    setLogLevel("info")
    net = Mininet(
        topo=LinearTopo(),
        switch=OF13Switch,
        controller=RemoteController,
    )
    net.start()
    CLI(net)
    net.stop()
