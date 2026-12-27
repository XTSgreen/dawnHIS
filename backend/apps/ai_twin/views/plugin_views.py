"""模块 08 声明式微插件 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, require_user


class PluginCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        return Response(facade.list_visible_plugins(actor), status=200)

    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        result = facade.create_or_update_plugin(actor, data)
        status = 200 if data.get("plugin_id") else 201
        return Response(result, status=status)


class PluginGenerateView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.generate_plugin_draft(
            actor,
            prompt=data.get("prompt") or data.get("text") or data.get("description") or "",
            department_code=data.get("department_code") or "",
            name=data.get("name") or "",
            plugin_key=data.get("plugin_key") or "",
        )
        return Response(result, status=200)


class PluginDetailView(APIView):
    def get(self, request, plugin_id):
        actor = require_user(request)
        return Response(facade.get_plugin(actor, plugin_id), status=200)

    def patch(self, request, plugin_id):
        actor = require_user(request)
        result = facade.create_or_update_plugin(
            actor, dict(body(request)), plugin_id=plugin_id,
        )
        return Response(result, status=200)


class PluginPreviewView(APIView):
    def post(self, request, plugin_id):
        actor = require_user(request)
        data = body(request)
        dsl_json = data.get("dsl_json") if "dsl_json" in data else None
        result = facade.preview_plugin_synthetic(
            actor, plugin_id=plugin_id, dsl_json=dsl_json,
        )
        return Response(result, status=200)


class PluginPromoteView(APIView):
    def post(self, request, plugin_id):
        actor = require_user(request)
        data = body(request)
        target = (
            data.get("target_scope") or data.get("scope_level")
            or data.get("target") or ""
        )
        result = facade.promote_plugin(
            actor, plugin_id, target_scope=target,
            expected_version=data.get("expected_version"),
            expected_dsl_hash=(
                data.get("expected_dsl_hash") or data.get("dsl_hash") or None
            ),
        )
        return Response(result, status=200)


class PluginTripView(APIView):
    def post(self, request, plugin_id):
        actor = require_user(request)
        data = body(request)
        reason = data.get("reason") or data.get("tripped_reason") or ""
        result = facade.trip_plugin(actor, plugin_id, reason=reason)
        return Response(result, status=200)


class PluginRestoreView(APIView):
    def post(self, request, plugin_id):
        actor = require_user(request)
        return Response(facade.restore_plugin(actor, plugin_id), status=200)


__all__ = [
    "PluginCollectionView", "PluginDetailView", "PluginGenerateView",
    "PluginPreviewView", "PluginPromoteView", "PluginRestoreView", "PluginTripView",
]
