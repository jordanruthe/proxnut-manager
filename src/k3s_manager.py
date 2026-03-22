from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)


class K3sManager:
    def __init__(self, api_url: str, token: str, verify_ssl: bool = True,
                 nodes: Optional[list[str]] = None):
        self.api_url = api_url
        self.token = token
        self.verify_ssl = verify_ssl
        self.target_nodes = nodes or []
        self._v1 = None
        self._apps_v1 = None

    def _get_client(self):
        if self._v1 is not None:
            return self._v1
        from kubernetes import client as k8s_client
        configuration = k8s_client.Configuration()
        configuration.host = self.api_url
        configuration.api_key = {"authorization": f"Bearer {self.token}"}
        configuration.verify_ssl = self.verify_ssl
        if not self.verify_ssl:
            configuration.assert_hostname = False
        configuration.connection_pool_maxsize = 4
        log.debug("k3s connecting to %s (verify_ssl=%s)", self.api_url, self.verify_ssl)
        api_client = k8s_client.ApiClient(configuration)
        self._v1 = k8s_client.CoreV1Api(api_client)
        self._apps_v1 = k8s_client.AppsV1Api(api_client)
        return self._v1

    def list_nodes(self) -> list[dict]:
        v1 = self._get_client()
        log.debug("k3s GET nodes")
        if self.target_nodes:
            items = [v1.read_node(name, _request_timeout=15) for name in self.target_nodes]
        else:
            items = v1.list_node(_request_timeout=15).items
        result = []
        for n in items:
            conditions = {c.type: c.status for c in (n.status.conditions or [])}
            result.append({
                "name": n.metadata.name,
                "unschedulable": bool(n.spec.unschedulable),
                "ready": conditions.get("Ready") == "True",
            })
        log.debug("k3s listed %d nodes", len(result))
        return result

    def list_pods(self) -> list[dict]:
        v1 = self._get_client()
        log.debug("k3s GET pods (all namespaces)")

        # Build ReplicaSet -> Deployment name map so we can show the deployment
        rs_to_deployment: dict[tuple[str, str], str] = {}
        try:
            for rs in self._apps_v1.list_replica_set_for_all_namespaces(_request_timeout=15).items:
                for owner in (rs.metadata.owner_references or []):
                    if owner.kind == "Deployment":
                        rs_to_deployment[(rs.metadata.namespace, rs.metadata.name)] = owner.name
        except Exception as e:
            log.warning("Could not fetch ReplicaSets for deployment mapping: %s", e)

        pods = v1.list_pod_for_all_namespaces(_request_timeout=15)
        result = []
        for p in pods.items:
            # Find the controlling owner reference
            controller_kind = None
            controller_name = None
            for ref in (p.metadata.owner_references or []):
                if ref.controller:
                    controller_kind = ref.kind
                    controller_name = ref.name
                    break

            # Resolve ReplicaSet -> Deployment
            deployment = None
            if controller_kind == "ReplicaSet" and controller_name:
                deployment = rs_to_deployment.get((p.metadata.namespace, controller_name), controller_name)
            elif controller_kind in ("DaemonSet", "StatefulSet", "Job", "CronJob"):
                deployment = controller_name

            result.append({
                "name": p.metadata.name,
                "namespace": p.metadata.namespace,
                "node": p.spec.node_name,
                "phase": p.status.phase,
                "ready": all(
                    cs.ready for cs in (p.status.container_statuses or [])
                ),
                "deployment": deployment,
                "controller_kind": controller_kind,
            })
        log.debug("k3s listed %d pods", len(result))
        return result
