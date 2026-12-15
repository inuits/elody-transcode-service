from os import getenv
from time import sleep

import app
import requests
from amqpstorm import Message
from converter.ffmpeg import FFMpegConvertError
from elody.job import (
    add_document_to_job,
    fail_job,
    finish_job,
    finish_job_with_warning,
    init_job,
    start_job,
)
from elody.util import get_boolean_env, get_raw_id
from rabbit import get_rabbit
from storage.http_storage_service import HttpStorageService
from transcoders import Transcoder


def __is_malformed_message(data, fields, mimetypes):
    if not all(x in data for x in fields):
        app.logger.error(f"Message malformed: missing one of {fields}")
        return True
    return bool(not any(x in data["mediafile"]["mimetype"] for x in mimetypes))


queue_prefix = getenv("QUEUE_PREFIX", "basic")
global_queue_type = getenv("QUEUE_TYPE", "classic")
routing_key_prefix = getenv("ROUTING_KEY_PREFIX", "dams")
delivery_limit = int(getenv("DELIVERY_LIMIT", "4"))


def __argument_wrapper(
    *,
    queue_name,
    routing_key,
    queue_type=global_queue_type,
    consumer_timeout=None,
    delivery_limit=delivery_limit,
):
    arguments = {"routing_key": routing_key}
    if getenv("AMQP_MANAGER", "amqpstorm_flask") == "amqpstorm_flask":
        arguments["queue_name"] = queue_name
        queue_arguments = {}
        if consumer_timeout:
            queue_arguments.update({"x-consumer-timeout": consumer_timeout})
        if queue_type:
            queue_arguments.update({"x-queue-type": queue_type})
        if delivery_limit and queue_type == "quorum":
            queue_arguments.update({"x-delivery-limit": delivery_limit})
        arguments["queue_arguments"] = queue_arguments
    return arguments


def __filesize_warning(filesize: str) -> bool:
    try:
        units = {"b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12}
        number, unit = [
            filesize_part.strip() for filesize_part in filesize.lower().split()
        ]
        size_bytes = float(number) * units[unit]
    except Exception:  # noqa: BLE001
        # This means something went wrong with the filesize calculations
        return False

    return size_bytes > 1 * units["gb"]


VIDEO_THUMBNAIL_GENERATION = get_boolean_env("VIDEO_THUMBNAIL_GENERATION", False)
MAX_REQUEUE_WAIT_SECONDS = 120


def __get_mediafile_state(data):
    """Look the mediafile up again: ("deleted" | "found" | "unknown", mediafile).

    Anything that is not a clear answer is "unknown", so a failing lookup never
    stops a transcode and never makes us drop one.
    """
    headers = {
        "Authorization": f"Bearer {getenv('STATIC_JWT')}",
        "X-From-Service": "transcode-service",
        **(data.get("headers") or {}),
    }
    try:
        response = requests.get(
            f"{getenv('COLLECTION_API_URL', '')}/mediafiles/{get_raw_id(data['mediafile'])}",
            headers=headers,
            timeout=30,
        )
        if response.status_code == 404:
            return "deleted", {}
        if response.status_code == 200:
            return "found", response.json()
    except Exception as ex:  # noqa: BLE001
        app.logger.warning(f"Could not look up the mediafile again: {ex}")
    return "unknown", {}


def __is_transcode_done(operation, mediafile):
    display_filename = mediafile.get("display_filename")
    thumbnail_filename = mediafile.get("thumbnail_filename")
    # The collection-api answers with the display_filename when the
    # thumbnail_filename is empty, so only a different value is a real thumbnail
    has_own_thumbnail = bool(thumbnail_filename) and (
        thumbnail_filename != display_filename
    )
    match operation:
        case "jpeg":
            return has_own_thumbnail
        case "mp4":
            return bool(display_filename) and (
                not VIDEO_THUMBNAIL_GENERATION or has_own_thumbnail
            )
        case "ptiff" | "mp3":
            return bool(display_filename)
    return False


def __get_requeue_wait(message):
    headers = (message.properties or {}).get("headers") or {}
    try:
        delivery_count = int(headers.get("x-delivery-count", 0))
    except (TypeError, ValueError):
        delivery_count = 0
    return min(MAX_REQUEUE_WAIT_SECONDS, 10 * 2**delivery_count)


def __reject_with_backoff(message):
    # Without a wait the message is back on the queue immediately, so all of
    # its deliveries are used up within seconds, while the writer we conflicted
    # with is probably still busy
    sleep(__get_requeue_wait(message))
    message.reject(requeue=True)


def __do_transcode(
    body,
    operation,
    mimetypes,
    error_message,
    redelivered=False,
):
    format_error_message = None
    data = body["data"]
    parent_job_id = data.get("parent_job_id")
    ignore_duplicates = bool(data.get("ignore_duplicates", False))
    if __is_malformed_message(
        data,
        ["mediafile", "mimetype"],
        mimetypes,  # Technically this check on mimetypes is no longer needed,
        # since we only bind to topics of the correct mimetype now
    ):
        return

    job_id = init_job(
        name=f"Transcode {data['mediafile']['original_filename']}",
        job_type=f"Transcode {operation}",
        get_rabbit=get_rabbit,
        user_email=data.get("user_email", "developers@inuits.eu"),
        parent_id=parent_job_id,
    )
    storage_service = HttpStorageService(
        getenv("STORAGE_API_URL", "http://storage-api:5000/"),
        getenv("COLLECTION_API_URL", ""),
        logger=app.logger,
    )
    try:
        filesize = data["mediafile"].get("filesize", "unknown")
        app.logger.info(
            f"Starting transcode for {data['mediafile']['original_filename']}, size: {filesize}"
        )
        if __filesize_warning(filesize):
            app.logger.warning(
                f"Filesize {filesize} large for mediafile {data['mediafile']['_id']}, may cause OOM"
            )
        start_job(job_id, get_rabbit=get_rabbit)
        if redelivered and not ignore_duplicates:
            # An earlier delivery may have finished the work before it failed
            # on something else, or the mediafile may have been deleted since
            state, mediafile = __get_mediafile_state(data)
            if state == "deleted":
                fail_job(
                    job_id,
                    get_rabbit=get_rabbit,
                    exception_message="Mediafile was deleted, nothing to transcode",
                )
                return
            if state == "found" and __is_transcode_done(operation, mediafile):
                finish_job_with_warning(
                    job_id,
                    info_message="Transcode already exists, skipped redelivered message",
                    get_rabbit=get_rabbit,
                )
                return
        if "headers" in data:
            transcoder = Transcoder.get_transcoder(operation, storage_service)
            transcoder.transcode(
                data["mediafile"],
                operation,
                data.get("headers"),
                parent_job_id,
                ignore_duplicate_check=ignore_duplicates,
            )
        else:
            transcoder = Transcoder.get_transcoder(operation, storage_service)
            transcoder.transcode(
                data["mediafile"],
                operation,
                parent_job_id=parent_job_id,
                ignore_duplicate_check=ignore_duplicates,
            )

        add_document_to_job(
            id=job_id,
            id_of_document_job_was_initiated_for=data["mediafile"]["_id"],
            get_rabbit=get_rabbit,
        )
        finish_job(job_id, get_rabbit=get_rabbit)
    except FFMpegConvertError as ex:
        format_error_message = (
            f"{error_message.format(data['mediafile']['filename'])} {ex.message}"
        )
        fail_job(job_id, get_rabbit=get_rabbit, exception_message=format_error_message)
        app.logger.exception(ex, stack_info=True)
        raise
    except Exception as ex:
        if __get_mediafile_state(data)[0] == "deleted":
            # Retrying cannot work, so acknowledge the message instead of requeuing
            app.logger.warning(
                f"Mediafile {get_raw_id(data['mediafile'])} was deleted during the transcode: {ex}"
            )
            fail_job(
                job_id,
                get_rabbit=get_rabbit,
                exception_message="Mediafile was deleted, nothing to transcode",
            )
            return
        format_error_message = (
            f"{error_message.format(data['mediafile']['filename'])} {ex}"
        )
        fail_job(job_id, get_rabbit=get_rabbit, exception_message=format_error_message)
        app.logger.exception(ex, stack_info=True)
        raise


@get_rabbit().queue(
    **__argument_wrapper(
        queue_name=f"{queue_prefix}.create.zip",
        routing_key=f"{routing_key_prefix}.create_zip",
        queue_type="quorum",
    ),
    auto_ack=False,
    full_message_object=True,
)
def create_zip(message: Message):
    body = message.json()
    data = body["data"]
    user_email = data.pop("user_email", None)
    try:
        Transcoder(
            storage_service=HttpStorageService(
                getenv("STORAGE_API_URL", "http://storage-api:5000/"),
                getenv("COLLECTION_API_URL", ""),
                logger=app.logger,
            )
        ).create_zip(
            data, data["auth_headers"], user_email=user_email, job_id=data.get("job_id")
        )
        if job_id := data.get("job_id"):
            finish_job(job_id, get_rabbit=get_rabbit)
        message.ack()
    except Exception as ex:  # noqa: BLE001
        app.logger.error(f"Could not create ZIP-file {ex}")
        app.logger.exception(ex, stack_info=True)
        message.reject(requeue=True)


@get_rabbit().queue(
    **__argument_wrapper(
        queue_name=f"{queue_prefix}.transcode.to.jpeg",
        routing_key=[
            f"{routing_key_prefix}.transcode_to_jpeg",
            f"{routing_key_prefix}.file_uploaded.image.*",
        ],
        queue_type="quorum",
    ),
    auto_ack=False,
    full_message_object=True,
)
def transcode_to_jpeg(message: Message):

    body = message.json()
    try:
        __do_transcode(
            body,
            "jpeg",
            ["image/"],
            "Transcoding {} to jpeg failed with:",
            redelivered=bool(message.redelivered),
        )
        message.ack()
    except:
        __reject_with_backoff(message)


@get_rabbit().queue(
    **__argument_wrapper(
        queue_name=f"{queue_prefix}.transcode.to.pdfthumbnail",
        routing_key=[
            f"{routing_key_prefix}.file_uploaded.application.pdf",
        ],
        queue_type="quorum",
    ),
    auto_ack=False,
    full_message_object=True,
)
def generate_pdf_thumbnail(message: Message):

    body = message.json()
    try:
        __do_transcode(
            body,
            "pdfthumbnail",
            ["application/pdf"],
            "Generating pdf thumbnail for {}  failed with:",
        )
        message.ack()
    except:
        message.reject(requeue=True)


@get_rabbit().queue(
    **__argument_wrapper(
        queue_name=f"{queue_prefix}.transcode.to.ptiff",
        routing_key=[
            f"{routing_key_prefix}.transcode_to_ptiff",
            f"{routing_key_prefix}.file_uploaded.image.*",
        ],
        queue_type="quorum",
    ),
    auto_ack=False,
    full_message_object=True,
)
def transcode_to_ptiff(message: Message):

    body = message.json()
    try:
        __do_transcode(
            body,
            "ptiff",
            ["image/"],
            "Transcoding {} to ptif failed with:",
            redelivered=bool(message.redelivered),
        )
        message.ack()
    except:
        __reject_with_backoff(message)


@get_rabbit().queue(
    **__argument_wrapper(
        queue_name=f"{queue_prefix}.transcode.to.mp3",
        routing_key=[
            f"{routing_key_prefix}.transcode_to_mp3",
            f"{routing_key_prefix}.file_uploaded.audio.*",
        ],
        queue_type="quorum",
    ),
    auto_ack=False,
    full_message_object=True,
)
def transcode_to_mp3(message: Message):
    body = message.json()
    try:
        __do_transcode(
            body,
            "mp3",
            ["audio/"],
            "Transcoding {} to mp3 failed with:",
            redelivered=bool(message.redelivered),
        )
        message.ack()
    except:
        __reject_with_backoff(message)


@get_rabbit().queue(
    **__argument_wrapper(
        queue_name=f"{queue_prefix}.transcode.to.mp4",
        routing_key=[
            f"{routing_key_prefix}.transcode_to_mp4",
            f"{routing_key_prefix}.file_uploaded.video.*",
        ],
        queue_type="quorum",
        consumer_timeout=14400000,
    ),
    auto_ack=False,
    full_message_object=True,
)
def transcode_to_mp4(message: Message):
    body = message.json()
    try:
        __do_transcode(
            body,
            "mp4",
            ["video/"],
            "Transcoding {} to mp4 failed with:",
            redelivered=bool(message.redelivered),
        )
        message.ack()
    except:
        __reject_with_backoff(message)
