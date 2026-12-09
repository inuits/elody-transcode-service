import os

from cloudevents.v1.conversion import to_dict
from cloudevents.v1.http import CloudEvent
from elody.job import init_job
from flask import request
from flask_restful import Resource, abort
from inuits_policy_based_auth import RequestContext
from policy_factory import authenticate, get_user_context
from rabbit import get_rabbit
from transcoders import Transcoder

ROUTING_KEY_PREFIX = os.getenv("ROUTING_KEY_PREFIX", "dams")


class BaseTranscode(Resource):
    def __is_malformed_message(self, data, fields, mimetypes):
        if not all(x in data for x in fields):
            abort(405, message="Malformed request body")
        if not any(x in data["mediafile"]["mimetype"] for x in mimetypes):
            abort(405, message="Mimetype not allowed")

    def _get_auth_headers(self):
        if tenant := request.headers.get("X-API-Key"):
            return {"X-API-Key": tenant}
        return {"Authorization": f"Bearer {os.getenv('STATIC_JWT')}"}

    def _get_request_body(self):
        if request_body := request.get_json(silent=True):
            return request_body
        abort(405, message="Invalid input")

    def post(self, operation, mimetypes, message):
        content = self._get_request_body()
        self.__is_malformed_message(content, ["mediafile", "mimetype"], mimetypes)
        if operation == "mp3" and content["mimetype"] == "audio/mpeg":
            abort(400, message=f"{content['mediafile']['filename']} is already an mp3")
        user_email = get_user_context().id
        try:
            Transcoder().transcode(
                content["mediafile"],
                operation,
                self._get_auth_headers(),
                user_email=user_email,
            )
        except Exception as ex:  # noqa: BLE001
            return str(ex), 400
        return message.format(content["mediafile"]["filename"]), 201


class JpegTranscode(BaseTranscode):
    @authenticate(RequestContext(request))
    def post(self):
        return super().post("jpg", ["image/"], "Successfully transcoded {} to jpeg")


class MP3Transcode(BaseTranscode):
    @authenticate(RequestContext(request))
    def post(self):
        return super().post("mp3", ["audio/"], "Successfully transcoded {} to mp3")


class MP4Transcode(BaseTranscode):
    @authenticate(RequestContext(request))
    def post(self):
        return super().post("mp4", ["video/"], "Successfully transcoded {} to mp4")


class PDFTranscode(BaseTranscode):
    @authenticate(RequestContext(request))
    def post(self):
        content = self._get_request_body()
        master_entity_id = request.args.get("master_entity_id", "", str)
        user_email = get_user_context().id
        try:
            Transcoder().transcode_multiple_mediafiles(
                content["mediafiles"],
                "pdf",
                self._get_auth_headers(),
                master_entity_id,
                user_email=user_email,
            )
        except Exception as ex:  # noqa: BLE001
            return str(ex), 400
        return (
            f"Successfully generated PDF from {len(content['mediafiles'])} images",
            201,
        )


class ZipTranscode(BaseTranscode):
    @authenticate(RequestContext(request))
    def post(self):
        attributes = {"type": "dams.create_zip", "source": "dams"}
        data = self._get_request_body()
        data["auth_headers"] = self._get_auth_headers()
        data["user_email"] = get_user_context().id
        data["job_id"] = init_job(
            name="Zip Download Creation",
            job_type="Download Creation",
            get_rabbit=get_rabbit,
            user_email=get_user_context().id,
            id_of_document_job_was_initiated_for=data.get("download_entity_id"),
        )
        event = to_dict(CloudEvent(attributes, data))
        get_rabbit().send(event, routing_key=f"{ROUTING_KEY_PREFIX}.create_zip")
        return (
            {
                "message": "ZIP creation job place on the queue",
                "job_id": data["job_id"],
            },
            201,
        )
