"""模块 08 数字孪生温启动仿真 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, int_param, merged_params, require_user


class SimulationCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        limit = int_param(params.get("limit"), 50, field="limit")
        return Response(facade.list_simulations(actor, limit=limit), status=200)

    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        result = facade.submit_simulation(actor, data)
        return Response(result, status=200 if result.get("replayed") else 201)


class SimulationDetailView(APIView):
    def get(self, request, simulation_id):
        actor = require_user(request)
        return Response(facade.get_simulation(actor, simulation_id), status=200)


class SimulationRunView(APIView):
    def post(self, request, simulation_id):
        actor = require_user(request)
        data = body(request)
        result = facade.run_simulation(
            simulation_id, actor=actor,
            worker_id=str(data.get("worker_id") or "worker-simpy"),
            lease_id=data.get("lease_id"),
            timeout_seconds=data.get("timeout_seconds"),
        )
        return Response(result, status=200)


class SimulationCancelView(APIView):
    def post(self, request, simulation_id):
        actor = require_user(request)
        return Response(facade.cancel_simulation(actor, simulation_id), status=200)


class TwinSnapshotView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        horizon = int_param(params.get("horizon_min"), 60, field="horizon_min")
        return Response(facade.snapshot_meta(actor, horizon_min=horizon), status=200)


__all__ = [
    "SimulationCancelView", "SimulationCollectionView", "SimulationDetailView",
    "SimulationRunView", "TwinSnapshotView",
]
