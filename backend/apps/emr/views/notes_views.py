"""病历草稿、签署、验签、版本查询与修订 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, content_value, idem_key, if_match, query_merged, reauth_password, require_user


class SaveNoteDraftView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        kwargs = {
            "encounter_id": data.get("encounter_id"),
            "note_type": data.get("note_type"),
            "content_json": content_value(data),
            "template_code": data.get("template_code"),
            "template_version": data.get("template_version", 1),
            "expected_version": if_match(request, data),
            "consult_id": data.get("consult_id"),
        }
        result = facade.save_note_draft(
            actor=actor, idempotency_key=idem_key(request), **kwargs,
        )
        return Response(result, status=201 if result.get("created") else 200)


class SignNoteView(APIView):
    def post(self, request, note_id):
        actor = require_user(request)
        data = body(request)
        result = facade.sign_note(
            note_id, expected_version=if_match(request, data),
            password=reauth_password(request, data), signed_at=data.get("signed_at"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class AmendNoteView(APIView):
    def post(self, request, note_id):
        actor = require_user(request)
        data = body(request)
        result = facade.amend_note(
            note_id=note_id, content_json=content_value(data),
            base_version_id=data.get("base_version_id"),
            reason_code=data.get("reason_code"),
            reason_text=data.get("reason_text") if data.get("reason_text") is not None else data.get("reason"),
            consult_id=data.get("consult_id"), defect_id=data.get("defect_id"),
            quality_defect_id=data.get("quality_defect_id"), auth_type=data.get("auth_type"),
            auth_ref_id=data.get("auth_ref_id"), expected_version=if_match(request, data),
            password=reauth_password(request, data), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class NoteVersionView(APIView):
    def get(self, request, note_id, version_ref):
        actor = require_user(request)
        if str(version_ref).isdigit():
            result = facade.get_note_version(note_id=note_id, version=int(version_ref), actor=actor)
        else:
            result = facade.get_note_version(note_id=note_id, version_id=version_ref, actor=actor)
        return Response(result, status=200)


class NoteVersionByIdView(APIView):
    def get(self, request, version_id):
        actor = require_user(request)
        return Response(facade.get_note_version(version_id=version_id, actor=actor), status=200)


class NoteDetailView(APIView):
    def get(self, request, note_id):
        actor = require_user(request)
        return Response(facade.get_note_version(note_id=note_id, actor=actor), status=200)


class VerifySnapshotView(APIView):
    def post(self, request, note_id=None, version_id=None):
        actor = require_user(request)
        data = body(request)
        result = facade.verify_note_snapshot(
            version_id=data.get("version_id") or version_id,
            note_id=note_id or data.get("note_id"),
            version=data.get("version"), content_json=data.get("content_json") if "content_json" in data else data.get("content"),
            snapshot_hash=data.get("snapshot_hash"), actor=actor,
        )
        return Response(result, status=200)


class ListNoteVersionsView(APIView):
    def get(self, request, note_id=None):
        actor = require_user(request)
        data = query_merged(request)
        result = facade.list_note_versions(
            encounter_id=data.get("encounter_id"), note_id=note_id or data.get("note_id"),
            note_type=data.get("note_type"), actor=actor,
        )
        return Response(result, status=200)


class NoteDiffView(APIView):
    def get(self, request, note_id):
        actor = require_user(request)
        data = query_merged(request)
        result = facade.diff_note_versions(
            note_id, from_version_id=data.get("from_version_id"),
            to_version_id=data.get("to_version_id"),
            from_version=data.get("from_version"), to_version=data.get("to_version"),
            actor=actor,
        )
        return Response(result, status=200)

    def post(self, request, note_id):
        return self.get(request, note_id)
