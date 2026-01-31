"""
ECMP controller with topology discovery + L3 learning (OpenFlow 1.3).

Run: ryu-manager --observe-links controller/ecmp.py
"""

from collections import defaultdict, deque

from fat_tree_model import (
    build_links,
    edge_host_ports,
    expected_links as fat_tree_expected_links,
    infer_k,
    seed_hosts,
)

from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import MAIN_DISPATCHER, CONFIG_DISPATCHER, DEAD_DISPATCHER, set_ev_cls
from ryu.ofproto import ofproto_v1_3
from ryu.lib import hub
from ryu.lib.packet import packet, ethernet, arp, ipv4
from ryu.lib.packet import ether_types
from ryu.topology import event
from ryu.topology.api import get_switch, get_link

app_manager.require_app("ryu.topology.switches")


class FatTreeECMP(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.topology_api_app = self
        self.datapaths = {}
        self.hosts = {}
        self.adj = defaultdict(set)
        self.link_ports = {}
        self.switch_ports = {}
        self.host_ports = defaultdict(set)
        self.group_for = {}
        self.group_ids = defaultdict(int)
        self.groups = defaultdict(set)
        self.table_miss_installed = set()
        self.packet_in_seen = 0
        self.configured = set()
        self._topo_thread = hub.spawn(self._topo_loop)
        self.fat_tree_ready = False
        self.fat_tree_k = None

    def _topo_loop(self):
        while True:
            self._update_topology()
            hub.sleep(1)

    def _ensure_fat_tree_model(self):
        k = infer_k(len(self.datapaths))
        if not k:
            return
        if self.fat_tree_ready and self.fat_tree_k is not None and k <= self.fat_tree_k:
            return
        adj, link_ports, _inter_ports = build_links(k)
        self.adj = adj
        self.link_ports = link_ports
        self.host_ports = edge_host_ports(k)
        self._apply_seed_hosts(k)
        for ip in list(self.hosts.keys()):
            self._install_routes_for_host(ip)
        self.fat_tree_ready = True
        self.fat_tree_k = k
        self.logger.info("topo: using fat-tree model k=%d", k)

    def _apply_seed_hosts(self, k):
        added = 0
        updated = 0
        for ip, expected in seed_hosts(k).items():
            entry = self.hosts.get(ip)
            if entry == expected:
                continue
            self.hosts[ip] = expected
            if entry is None:
                added += 1
            else:
                updated += 1
        if added or updated:
            self.logger.info("seed: fat-tree hosts added=%d updated=%d", added, updated)

    def _install_table_miss(self, dp):
        if dp.id in self.table_miss_installed:
            return
        ofp = dp.ofproto
        parser = dp.ofproto_parser
        match = parser.OFPMatch()
        actions = [parser.OFPActionOutput(ofp.OFPP_CONTROLLER, ofp.OFPCML_NO_BUFFER)]
        inst = [parser.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, actions)]
        dp.send_msg(parser.OFPFlowMod(datapath=dp, priority=0, match=match, instructions=inst))
        self.table_miss_installed.add(dp.id)

    def _set_miss_send_len(self, dp):
        if dp.id in self.configured:
            return
        ofp = dp.ofproto
        parser = dp.ofproto_parser
        dp.send_msg(parser.OFPSetConfig(datapath=dp, flags=0, miss_send_len=ofp.OFPCML_NO_BUFFER))
        self.configured.add(dp.id)

    def _update_topology(self):
        if self.fat_tree_ready:
            return
        switches = get_switch(self.topology_api_app, None)
        links = get_link(self.topology_api_app, None)

        switch_ports = {}
        for sw in switches:
            switch_ports[sw.dp.id] = set(port.port_no for port in sw.ports)

        adj = defaultdict(set)
        link_ports = {}
        inter_ports = defaultdict(set)
        fallback_k = None
        k = infer_k(len(switch_ports))
        expected_link_count = fat_tree_expected_links(k) if k else None
        if links and (expected_link_count is None or len(links) == expected_link_count):
            for link in links:
                src = link.src.dpid
                dst = link.dst.dpid
                adj[src].add(dst)
                adj[dst].add(src)
                link_ports[(src, dst)] = link.src.port_no
                link_ports[(dst, src)] = link.dst.port_no
                inter_ports[src].add(link.src.port_no)
                inter_ports[dst].add(link.dst.port_no)
            self.logger.info("topo: switches=%d links=%d", len(switch_ports), len(links))
        elif k:
            fallback_k = k
            adj, link_ports, inter_ports = build_links(k)
            if links:
                self.logger.info(
                    "topo: switches=%d links=%d (fat-tree override k=%d)",
                    len(switch_ports), len(links), k
                )
            else:
                self.logger.info(
                    "topo: switches=%d links=0 (fat-tree fallback k=%d)",
                    len(switch_ports), k
                )
            self._apply_seed_hosts(k)
        else:
            self.logger.info("topo: switches=%d links=%d", len(switch_ports), len(links))

        host_ports = {}
        for dpid, ports in switch_ports.items():
            hp = set(ports) - inter_ports.get(dpid, set())
            hp.discard(ofproto_v1_3.OFPP_LOCAL)
            hp.discard(0)
            host_ports[dpid] = hp

        if fallback_k:
            default_edge_ports = edge_host_ports(fallback_k)
            for dpid, ports in default_edge_ports.items():
                if dpid not in host_ports or not host_ports[dpid]:
                    host_ports[dpid] = set(ports)

        self.switch_ports = switch_ports
        self.adj = adj
        self.link_ports = link_ports
        self.host_ports = host_ports
        for ip in list(self.hosts.keys()):
            self._install_routes_for_host(ip)
        self._ensure_fat_tree_model()

    def _compute_distances(self, dst_dpid):
        dist = {dst_dpid: 0}
        queue = deque([dst_dpid])
        while queue:
            cur = queue.popleft()
            for nbr in self.adj.get(cur, []):
                if nbr not in dist:
                    dist[nbr] = dist[cur] + 1
                    queue.append(nbr)
        return dist

    def _ensure_group(self, dp, dst_ip, ports):
        dpid = dp.id
        key = (dpid, dst_ip)
        group_id = self.group_for.get(key)
        if group_id is None:
            self.group_ids[dpid] += 1
            group_id = self.group_ids[dpid]
            self.group_for[key] = group_id

        if group_id in self.groups[dpid]:
            return group_id

        ofp = dp.ofproto
        parser = dp.ofproto_parser
        buckets = [
            parser.OFPBucket(
                weight=1,
                watch_port=ofp.OFPP_ANY,
                watch_group=ofp.OFPG_ANY,
                actions=[parser.OFPActionOutput(port)],
            )
            for port in ports
        ]
        req = parser.OFPGroupMod(
            datapath=dp,
            command=ofp.OFPGC_ADD,
            type_=ofp.OFPGT_SELECT,
            group_id=group_id,
            buckets=buckets,
        )
        dp.send_msg(req)
        self.groups[dpid].add(group_id)
        return group_id

    def _actions_for_host(self, dp, host, dist, dst_ip):
        parser = dp.ofproto_parser
        dpid = dp.id
        if dpid == host["dpid"]:
            return [parser.OFPActionOutput(host["port"])]

        if dpid not in dist:
            return []

        next_hops = [
            nbr for nbr in self.adj.get(dpid, [])
            if dist.get(nbr) == dist[dpid] - 1
        ]
        ports = [self.link_ports.get((dpid, nbr)) for nbr in next_hops]
        ports = [port for port in ports if port is not None]
        if not ports:
            return []
        if len(ports) == 1:
            return [parser.OFPActionOutput(ports[0])]

        group_id = self._ensure_group(dp, dst_ip, ports)
        return [parser.OFPActionGroup(group_id)]

    def _install_ip_flow(self, dp, dst_ip, actions):
        parser = dp.ofproto_parser
        match = parser.OFPMatch(eth_type=0x0800, ipv4_dst=dst_ip)
        inst = [parser.OFPInstructionActions(dp.ofproto.OFPIT_APPLY_ACTIONS, actions)]
        dp.send_msg(parser.OFPFlowMod(datapath=dp, priority=10, match=match, instructions=inst))

    def _install_routes_for_host(self, dst_ip):
        host = self.hosts.get(dst_ip)
        if not host:
            return
        dist = self._compute_distances(host["dpid"])
        installed = 0
        for dp in self.datapaths.values():
            actions = self._actions_for_host(dp, host, dist, dst_ip)
            if actions:
                self._install_ip_flow(dp, dst_ip, actions)
                installed += 1
        self.logger.info("routes: dst=%s installed=%d", dst_ip, installed)

    def _learn_host(self, ip, mac, dpid, port):
        if not ip or not mac:
            return
        entry = self.hosts.get(ip)
        host_ports = self.host_ports.get(dpid)
        if host_ports and port not in host_ports:
            return
        if self.fat_tree_ready and entry:
            return
        if entry and entry["dpid"] == dpid and entry["port"] == port and entry["mac"] == mac:
            return
        self.hosts[ip] = {"dpid": dpid, "port": port, "mac": mac}
        self.logger.info("learn: ip=%s mac=%s dpid=%s port=%s", ip, mac, dpid, port)
        self._install_routes_for_host(ip)

    def _send_arp_reply(self, dp, in_port, requester_mac, requester_ip, target_ip):
        target = self.hosts.get(target_ip)
        if not target:
            return
        parser = dp.ofproto_parser
        ofp = dp.ofproto

        pkt = packet.Packet()
        pkt.add_protocol(ethernet.ethernet(
            ethertype=ether_types.ETH_TYPE_ARP,
            src=target["mac"],
            dst=requester_mac,
        ))
        pkt.add_protocol(arp.arp(
            opcode=arp.ARP_REPLY,
            src_mac=target["mac"],
            src_ip=target_ip,
            dst_mac=requester_mac,
            dst_ip=requester_ip,
        ))
        pkt.serialize()

        actions = [parser.OFPActionOutput(in_port)]
        out = parser.OFPPacketOut(
            datapath=dp,
            buffer_id=ofp.OFP_NO_BUFFER,
            in_port=ofp.OFPP_CONTROLLER,
            actions=actions,
            data=pkt.data,
        )
        dp.send_msg(out)

    def _deliver_arp_reply(self, dst_ip, data):
        host = self.hosts.get(dst_ip)
        if not host:
            return
        dp = self.datapaths.get(host["dpid"])
        if not dp:
            return
        parser = dp.ofproto_parser
        ofp = dp.ofproto
        actions = [parser.OFPActionOutput(host["port"])]
        out = parser.OFPPacketOut(
            datapath=dp,
            buffer_id=ofp.OFP_NO_BUFFER,
            in_port=ofp.OFPP_CONTROLLER,
            actions=actions,
            data=data,
        )
        dp.send_msg(out)

    def _flood_arp(self, data, src_dpid, in_port):
        for dpid, ports in self.host_ports.items():
            dp = self.datapaths.get(dpid)
            if not dp:
                continue
            parser = dp.ofproto_parser
            ofp = dp.ofproto
            flood_ports = ports
            if not flood_ports:
                flood_ports = {
                    p for p in self.switch_ports.get(dpid, set())
                    if p not in (ofp.OFPP_LOCAL, 0)
                }
            for port in flood_ports:
                if dpid == src_dpid and port == in_port:
                    continue
                actions = [parser.OFPActionOutput(port)]
                out = parser.OFPPacketOut(
                    datapath=dp,
                    buffer_id=ofp.OFP_NO_BUFFER,
                    in_port=ofp.OFPP_CONTROLLER,
                    actions=actions,
                    data=data,
                )
                dp.send_msg(out)

    @set_ev_cls(event.EventSwitchEnter)
    def switch_enter_handler(self, ev):
        self._update_topology()

    @set_ev_cls(event.EventSwitchLeave)
    def switch_leave_handler(self, ev):
        self._update_topology()

    @set_ev_cls(event.EventLinkAdd)
    def link_add_handler(self, ev):
        self._update_topology()

    @set_ev_cls(event.EventLinkDelete)
    def link_delete_handler(self, ev):
        self._update_topology()

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        dp = ev.msg.datapath
        self.datapaths[dp.id] = dp
        self._set_miss_send_len(dp)
        self._install_table_miss(dp)
        self.logger.info("switch_features: dpid=%s", dp.id)
        self._ensure_fat_tree_model()

        for ip in list(self.hosts.keys()):
            self._install_routes_for_host(ip)

    @set_ev_cls(ofp_event.EventOFPStateChange, [MAIN_DISPATCHER, CONFIG_DISPATCHER, DEAD_DISPATCHER])
    def state_change_handler(self, ev):
        dp = ev.datapath
        if ev.state == MAIN_DISPATCHER:
            self.datapaths[dp.id] = dp
            self._set_miss_send_len(dp)
            self._install_table_miss(dp)
            self.logger.info("state_change: dpid=%s state=MAIN", dp.id)
            for ip in list(self.hosts.keys()):
                self._install_routes_for_host(ip)
            self._ensure_fat_tree_model()
        elif ev.state == CONFIG_DISPATCHER:
            self.logger.info("state_change: dpid=%s state=CONFIG", dp.id)
        elif ev.state == DEAD_DISPATCHER:
            self.datapaths.pop(dp.id, None)
            self.logger.info("state_change: dpid=%s state=DEAD", dp.id)

    @set_ev_cls(ofp_event.EventOFPErrorMsg, [MAIN_DISPATCHER, CONFIG_DISPATCHER])
    def error_msg_handler(self, ev):
        msg = ev.msg
        self.logger.error("ofp_error: type=%s code=%s data=%r", msg.type, msg.code, msg.data)
    @set_ev_cls(ofp_event.EventOFPPacketIn, [MAIN_DISPATCHER, CONFIG_DISPATCHER])
    def packet_in_handler(self, ev):
        msg = ev.msg
        dp = msg.datapath
        ofp = dp.ofproto
        parser = dp.ofproto_parser
        in_port = msg.match["in_port"]

        pkt = packet.Packet(msg.data)
        if self.packet_in_seen < 5:
            self.packet_in_seen += 1
            self.logger.info(
                "packet_in: dpid=%s in_port=%s total_len=%s data_len=%s buffer_id=%s",
                dp.id, in_port, msg.total_len, len(msg.data), msg.buffer_id
            )
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth is None or eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        arp_pkt = pkt.get_protocol(arp.arp)
        if arp_pkt:
            if not self.adj:
                self._update_topology()
            self._learn_host(arp_pkt.src_ip, arp_pkt.src_mac, dp.id, in_port)
            if arp_pkt.opcode == arp.ARP_REQUEST:
                if arp_pkt.dst_ip in self.hosts:
                    self._send_arp_reply(dp, in_port, eth.src, arp_pkt.src_ip, arp_pkt.dst_ip)
                else:
                    self._flood_arp(msg.data, dp.id, in_port)
            elif arp_pkt.opcode == arp.ARP_REPLY:
                self._deliver_arp_reply(arp_pkt.dst_ip, msg.data)
            return

        ip_pkt = pkt.get_protocol(ipv4.ipv4)
        if not ip_pkt:
            return

        if not self.adj:
            self._update_topology()
        self._learn_host(ip_pkt.src, eth.src, dp.id, in_port)
        host = self.hosts.get(ip_pkt.dst)
        if not host:
            return

        dist = self._compute_distances(host["dpid"])
        actions = self._actions_for_host(dp, host, dist, ip_pkt.dst)
        if not actions:
            return

        self._install_ip_flow(dp, ip_pkt.dst, actions)
        data = None if msg.buffer_id != ofp.OFP_NO_BUFFER else msg.data
        out = parser.OFPPacketOut(
            datapath=dp,
            buffer_id=msg.buffer_id,
            in_port=in_port,
            actions=actions,
            data=data,
        )
        dp.send_msg(out)
